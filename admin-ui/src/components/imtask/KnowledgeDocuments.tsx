import { useCallback, useEffect, useRef, useState } from 'react';
import { ArrowUpFromLine, FileText, RefreshCw, Search } from 'lucide-react';
import { ApiRequestError, api, plainError } from '../../lib/api';
import { useToast } from '../../lib/toast';

export interface KnowledgeUploadLimits {
  extensions: string[];
  max_file_bytes: number;
  max_batch_files: number;
  ocr_enabled?: boolean;
  ocr_vl_enabled?: boolean;
  ocr_max_pages?: number;
}

interface KnowledgeDocument {
  id: string;
  filename: string;
  status: string;
  chunk_count: number | null;
  event_count: number | null;
  updated_at: string | null;
  progress: number | null;
  processing_stage: string | null;
  error: string | null;
  warning: string | null;
  deletion_job: { error: string | null } | null;
  replacement: {
    filename: string;
    stage: 'processing_new' | 'deleting_old';
    error: string | null;
  } | null;
  ocr?: {
    mode: string;
    target_filename: string;
    done_pages: number;
    total_pages: number;
    replace_document_id: string | null;
  } | null;
}

interface Props {
  endpoint: string;
  sourceId: string;
  sourceName: string;
  limits: KnowledgeUploadLimits;
  onCount: (id: string, count: number) => void;
}

const statusNames: Record<string, string> = {
  ocr_pending: '等待 OCR', ocr_processing: 'OCR 解析中',
  pending: '排队中', processing: '处理中', loading: '解析及入库中', extracting: '抽取中',
  pausing: '暂停中', paused: '已暂停', ready: '已就绪', failed: '处理失败',
  deleting: '删除中', delete_failed: '删除失败',
};
const progressing = new Set(['ocr_pending', 'ocr_processing', 'pending', 'processing', 'loading', 'extracting', 'pausing', 'deleting']);
const imageSuffixes = new Set(['.png', '.jpg', '.jpeg', '.webp']);
const actionClass = 'inline-flex items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-sm font-medium text-slate-700 disabled:opacity-50';
const formatTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'short',
});

function documentTime(value: string | null) {
  const date = value ? new Date(value) : null;
  return date && Number.isFinite(date.getTime()) ? formatTime.format(date) : '—';
}

export function KnowledgeDocuments({ endpoint, sourceId, sourceName, limits, onCount }: Props) {
  const toast = useToast();
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [action, setAction] = useState('');
  const [issues, setIssues] = useState<string[]>([]);
  const [query, setQuery] = useState('');
  const [dragging, setDragging] = useState(false);
  const [ocrMode, setOcrMode] = useState<'ocr' | 'vl'>('ocr');
  const uploadInput = useRef<HTMLInputElement>(null);
  const replaceInput = useRef<HTMLInputElement>(null);
  const replaceTarget = useRef<KnowledgeDocument | null>(null);
  const inFlight = useRef<Promise<void> | null>(null);
  const mounted = useRef(false);
  const path = `${endpoint}/sources/${encodeURIComponent(sourceId)}/documents`;

  const load = useCallback(async (afterMutation = false) => {
    if (inFlight.current) {
      await inFlight.current;
      if (!afterMutation || !mounted.current) return;
    }
    inFlight.current = (async () => {
      try {
        const response = await api.get<{ documents: KnowledgeDocument[] }>(path);
        if (!mounted.current) return;
        setDocuments(response.documents);
        onCount(sourceId, response.documents.length);
        setLoadError('');
      } catch (err) {
        if (mounted.current) setLoadError(plainError((err as Error).message));
      } finally {
        inFlight.current = null;
        if (mounted.current) setLoading(false);
      }
    })();
    await inFlight.current;
  }, [onCount, path, sourceId]);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => { mounted.current = false; };
  }, [load]);

  const pending = documents.some(doc => progressing.has(doc.status) || (doc.replacement && !doc.replacement.error));
  useEffect(() => {
    if (!pending || action) return;
    let inFlight = false;
    const poll = async () => {
      if (document.hidden || inFlight) return;
      inFlight = true;
      try {
        await load();
      } finally {
        inFlight = false;
      }
    };
    const interval = window.setInterval(poll, 3000);
    document.addEventListener('visibilitychange', poll);
    return () => {
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', poll);
    };
  }, [action, load, pending]);

  const maxMiB = limits.max_file_bytes / (1024 * 1024);
  const accept = limits.extensions.join(',');
  const visible = documents.filter(doc => doc.filename.toLowerCase().includes(query.trim().toLowerCase()));

  function validate(files: File[]) {
    return files.flatMap(file => {
      const suffix = file.name.toLowerCase().match(/\.[^.]+$/)?.[0] ?? '';
      if (!limits.extensions.includes(suffix)) return [`${file.name} 的格式不受支持`];
      if (!file.size) return [`${file.name} 是空文件`];
      if (file.size > limits.max_file_bytes) return [`${file.name} 超过 ${maxMiB} MiB`];
      return [];
    });
  }

  async function upload(files: File[]) {
    if (!files.length || action || loading) return;
    if (loadError) {
      setIssues(['请先刷新文档列表后再上传，以便核对是否存在同名文档']);
      return;
    }
    const validation = validate(files);
    setIssues(validation);
    if (validation.length) return;
    const normalizeName = (name: string) => name.replace(/\\/g, '/').split('/').pop()?.trim().toLowerCase() ?? '';
    const candidateNamesFor = (name: string) => {
      const base = normalizeName(name);
      const suffix = base.match(/\.[^.]+$/)?.[0] ?? '';
      if (limits.ocr_enabled && (imageSuffixes.has(suffix) || suffix === '.pdf')) {
        const stem = base.slice(0, -suffix.length);
        return stem ? [base, `${stem}.md`] : [base];
      }
      return [base];
    };
    const existingNames = new Set(
      documents.filter(doc => doc.status !== 'deleting').flatMap(doc => {
        const names = [normalizeName(doc.filename)];
        if (doc.ocr?.target_filename) names.push(normalizeName(doc.ocr.target_filename));
        return names;
      }),
    );
    const seenInBatch = new Set<string>();
    const existingDupes: string[] = [];
    const batchDupes: string[] = [];
    for (const file of files) {
      const keys = candidateNamesFor(file.name);
      if (keys.some(key => existingNames.has(key)) && !existingDupes.includes(file.name)) existingDupes.push(file.name);
      if (keys.some(key => seenInBatch.has(key)) && !batchDupes.includes(file.name)) batchDupes.push(file.name);
      keys.forEach(key => seenInBatch.add(key));
    }
    if (existingDupes.length || batchDupes.length) {
      const formatNames = (names: string[]) => names.slice(0, 3).map(name => `「${name}」`).join('、')
        + (names.length > 3 ? ` 等 ${names.length} 个文件` : '');
      const hints: string[] = [];
      if (existingDupes.length) hints.push(`当前信源已存在同名文档 ${formatNames(existingDupes)}（如需更新原文档建议使用对应行的「替换更新」）`);
      if (batchDupes.length) hints.push(`本次选择的待上传文件中包含同名文件 ${formatNames(batchDupes)}`);
      if (!window.confirm(`${hints.join('；')}。直接上传会新增重复文件，是否仍继续上传？`)) return;
    }
    setAction('正在上传…');
    const errors: string[] = [];
    let accepted = 0;
    try {
      for (let offset = 0; offset < files.length && mounted.current; offset += limits.max_batch_files) {
        const batch = files.slice(offset, offset + limits.max_batch_files);
        const body = new FormData();
        batch.forEach(file => body.append('files', file));
        if (limits.ocr_enabled && limits.ocr_vl_enabled && ocrMode === 'vl') {
          body.append('ocr_mode', 'vl');
        }
        try {
          const response = await api.post<{ results: Array<{ filename: string; document?: { status?: string }; error?: string }> }>(path, body);
          response.results.forEach(result => {
            if (result.error) errors.push(`${result.filename} · ${result.error}`);
            else accepted += 1;
          });
        } catch (err) {
          errors.push(`${batch.map(file => file.name).join('、')} · ${plainError((err as Error).message)}`);
        }
      }
      if (mounted.current) {
        setIssues(errors);
        if (accepted) toast.success(`已提交 ${accepted} 个文档，正在后台处理`);
        await load(true);
      }
    } finally {
      if (mounted.current) setAction('');
    }
  }

  async function replaceDocument(target: KnowledgeDocument, file: File) {
    if (action) return;
    const validation = validate([file]);
    setIssues(validation);
    if (validation.length) return;
    if (!window.confirm(`使用「${file.name}」替换「${target.filename}」？新文档生成可查询分块后，将删除旧文档和索引。`)) return;
    const body = new FormData();
    body.append('file', file);
    if (limits.ocr_enabled && limits.ocr_vl_enabled && ocrMode === 'vl') {
      body.append('ocr_mode', 'vl');
    }
    setAction('正在上传替换文件…');
    try {
      await api.post(`${path}/${encodeURIComponent(target.id)}/replace`, body);
      toast.success('替换任务已提交，新文档就绪前会保留原文档');
    } catch (err) {
      setIssues([plainError((err as Error).message)]);
    } finally {
      await load(true);
      setAction('');
    }
  }

  async function reprocessDocument(doc: KnowledgeDocument) {
    if (action) return;
    setIssues([]);
    setAction('正在提交重试解析…');
    try {
      await api.post(`${path}/${encodeURIComponent(doc.id)}/reprocess`, {});
      toast.success(`已重新提交「${doc.filename}」解析任务`);
    } catch (err) {
      const apiErr = err instanceof ApiRequestError ? err : null;
      const token = apiErr?.code === 'KB_DOCUMENT_RESTART_REQUIRED'
        ? (apiErr.data?.confirmation_token || apiErr.data?.error?.confirmation_token || '')
        : '';
      if (token) {
        if (!window.confirm(`${plainError(apiErr!.message)}\n\n是否确认从头重新解析「${doc.filename}」？`)) {
          return;
        }
        try {
          await api.post(`${path}/${encodeURIComponent(doc.id)}/reprocess`, { confirmation_token: token });
          toast.success(`已确认并重新提交「${doc.filename}」解析任务`);
          return;
        } catch (confirmErr) {
          setIssues([plainError((confirmErr as Error).message)]);
          return;
        }
      }
      setIssues([plainError((err as Error).message)]);
    } finally {
      await load(true);
      setAction('');
    }
  }

  async function deleteDocument(doc: KnowledgeDocument) {
    if (!window.confirm(`确认删除「${doc.filename}」及其索引？删除会影响知识库查询结果。`)) return;
    setIssues([]);
    setAction('正在提交删除…');
    try {
      await api.delete(`${path}/${encodeURIComponent(doc.id)}`);
      toast.success('文档删除任务已提交');
    } catch (err) {
      setIssues([plainError((err as Error).message)]);
    } finally {
      await load(true);
      setAction('');
    }
  }

  return (
    <section className="min-w-0 space-y-4 rounded-2xl border border-slate-200/90 bg-white p-5 shadow-2xs">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="font-semibold text-slate-900">文档管理</h3>
          <p className="mt-1 text-sm text-slate-600">{sourceName} · {documents.length} 个文档</p>
        </div>
        <button type="button" className={actionClass} disabled={loading || !!action} onClick={() => void load()}>
          <RefreshCw className="h-4 w-4" />刷新文档
        </button>
      </div>

      <input ref={uploadInput} type="file" multiple accept={accept} className="hidden" onChange={event => {
        const files = Array.from(event.currentTarget.files ?? []);
        event.currentTarget.value = '';
        void upload(files);
      }} />
      <input ref={replaceInput} type="file" accept={accept} className="hidden" onChange={event => {
        const file = event.currentTarget.files?.[0];
        const target = replaceTarget.current;
        event.currentTarget.value = '';
        replaceTarget.current = null;
        if (file && target) void replaceDocument(target, file);
      }} />
      {limits.ocr_enabled && limits.ocr_vl_enabled && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200/80 bg-slate-50/70 px-3 py-2 text-xs text-slate-600">
          <span>图片识别模式（扫描 PDF 默认走标准 OCR）</span>
          <div className="inline-flex gap-1 rounded-lg bg-white p-0.5 ring-1 ring-slate-200">
            <button type="button" onClick={() => setOcrMode('ocr')}
              className={`rounded-md px-2.5 py-1 font-medium ${ocrMode === 'ocr' ? 'bg-blue-600 text-white' : 'text-slate-600 hover:bg-slate-50'}`}>
              标准文档 / 表格 OCR
            </button>
            <button type="button" onClick={() => setOcrMode('vl')}
              className={`rounded-md px-2.5 py-1 font-medium ${ocrMode === 'vl' ? 'bg-blue-600 text-white' : 'text-slate-600 hover:bg-slate-50'}`}>
              流程图 / 海报视觉理解
            </button>
          </div>
        </div>
      )}
      <button type="button" disabled={!!action || loading} onClick={() => uploadInput.current?.click()}
        onDragOver={event => { event.preventDefault(); if (!action && !loading) setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={event => { event.preventDefault(); setDragging(false); if (!action && !loading) void upload(Array.from(event.dataTransfer.files)); }}
        className={`flex w-full flex-col items-center gap-2 rounded-lg border border-dashed px-4 py-5 text-slate-700 disabled:opacity-50 ${dragging ? 'border-blue-500 bg-blue-50' : 'border-slate-300 bg-slate-50 hover:border-blue-400'}`}>
        <ArrowUpFromLine className="h-5 w-5 text-blue-700" />
        <span className="text-sm font-semibold">拖放文件到这里，或点击上传</span>
        <span className="text-xs text-slate-500">
          {limits.extensions.join('、')}，每个文件最多 {maxMiB} MiB
          {limits.ocr_enabled ? `；扫描 PDF（≤${limits.ocr_max_pages ?? 80} 页）与图片将自动异步 OCR 转为 Markdown` : ''}
        </span>
      </button>
      {action && <p role="status" className="text-sm text-blue-700">{action}</p>}
      {issues.length > 0 && <ul role="alert" className="list-disc space-y-1 rounded-lg bg-rose-50 py-2 pl-7 pr-3 text-sm text-rose-700">
        {issues.map((message, index) => <li key={index}>{message}</li>)}
      </ul>}
      {loadError && <p role="alert" className="text-sm text-rose-700">{loadError}</p>}
      <label className="flex max-w-sm items-center gap-2 rounded-lg border border-slate-200 px-3 py-2 text-slate-500">
        <Search className="h-4 w-4" />
        <input type="search" aria-label="按文件名搜索" placeholder="按文件名搜索" value={query}
          onChange={event => setQuery(event.target.value)} className="w-full bg-transparent text-sm text-slate-800 outline-none" />
      </label>
      {loading ? <p role="status" className="text-sm text-slate-500">正在读取文档…</p> : visible.length ? (
        <div className="overflow-x-auto rounded-lg border border-slate-200">
          <table className="w-full min-w-[600px] text-left text-sm">
            <thead className="bg-slate-50 text-xs text-slate-500">
              <tr>
                <th scope="col" className="px-3 py-2">文件名</th>
                <th scope="col" className="px-3 py-2">状态</th>
                <th scope="col" className="px-3 py-2">分块 / 事件</th>
                <th scope="col" className="px-3 py-2">更新时间</th>
                <th scope="col" className="px-3 py-2 text-right">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {visible.map(doc => {
                const isOcrVirtual = doc.id.startsWith('ocr_');
                const replacing = doc.replacement?.error ? null : doc.replacement;
                const disabled = !!action || !!replacing || doc.status === 'deleting' || doc.status === 'ocr_pending' || doc.status === 'ocr_processing';
                const detail = doc.error || doc.deletion_job?.error;
                return (
                  <tr key={doc.id} className="align-top">
                    <td className="max-w-80 space-y-1 px-3 py-3">
                      <div className="flex items-start gap-2 font-medium text-slate-800">
                        <FileText className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" />
                        <span className="break-all">{doc.filename}</span>
                      </div>
                      {doc.ocr && <p className="text-xs text-slate-500">
                        OCR 预处理 → {doc.ocr.target_filename}{doc.ocr.mode === 'vl' ? '（视觉理解模式）' : ''}
                      </p>}
                      {doc.warning && <p className="text-xs text-amber-800">{doc.warning}</p>}
                      {detail && <p className="break-words text-xs text-rose-700">{detail}</p>}
                      {doc.replacement?.error && <p className="text-xs text-rose-700">{doc.replacement.error}</p>}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3">
                      <span className={`rounded px-2 py-0.5 text-xs ${doc.status === 'ready' ? 'bg-emerald-50 text-emerald-800' :
                        doc.status.endsWith('failed') ? 'bg-rose-50 text-rose-700' :
                        doc.status.startsWith('ocr_') ? 'bg-blue-50 text-blue-700' : 'bg-slate-100 text-slate-700'}`}>
                        {statusNames[doc.status] || doc.status}
                        {doc.status === 'ocr_processing' && doc.ocr && doc.ocr.total_pages > 1
                          ? ` · ${doc.ocr.done_pages}/${doc.ocr.total_pages} 页 (${doc.progress ?? 0}%)`
                          : ['ocr_processing', 'loading', 'extracting', 'processing'].includes(doc.status) && doc.progress != null && ` · ${doc.progress}%`}
                      </span>
                      {replacing && <p className="mt-1 text-xs text-blue-700">
                        {replacing.stage === 'deleting_old' ? '正在清理旧文档' : '等待新文档就绪'}
                      </p>}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3 text-slate-600">{doc.chunk_count ?? '—'} / {doc.event_count ?? '—'}</td>
                    <td className="whitespace-nowrap px-3 py-3 text-slate-600">{documentTime(doc.updated_at)}</td>
                    <td className="whitespace-nowrap px-3 py-2.5 text-right">
                      {(doc.status === 'failed' || (doc.status === 'paused' && doc.processing_stage === 'waiting_confirmation')) && (
                        <button type="button" className={`${actionClass} mr-2 border-blue-200 text-blue-700 hover:bg-blue-50`}
                          disabled={disabled} onClick={() => void reprocessDocument(doc)}>
                          {doc.status === 'paused' ? '确认重解析' : '重试解析'}
                        </button>
                      )}
                      {!isOcrVirtual && (
                        <button type="button" className={actionClass} disabled={disabled || doc.status === 'delete_failed'}
                          onClick={() => { replaceTarget.current = doc; replaceInput.current?.click(); }}>替换更新</button>
                      )}
                      <button type="button" className={`${actionClass} ml-2 text-rose-700`}
                        disabled={disabled} onClick={() => void deleteDocument(doc)}>
                        {doc.status === 'delete_failed' ? '重试删除' : '删除'}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : !loadError && <p className="text-sm text-slate-500">{query.trim() ? '没有匹配的文档。' : '该信源还没有文档。'}</p>}
    </section>
  );
}
