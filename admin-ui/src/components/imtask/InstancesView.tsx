import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLoadMore, type ListPage } from '../../lib/useLoadMore';
import {
  CheckCircle2,
  XCircle,
  Clock,
  AlertTriangle,
  Eye,
  RotateCcw,
  ChevronLeft,
  ChevronRight,
  X,
  Bell,
  Smartphone,
  Users,
  Calendar,
  Search,
  ListFilter,
  Download,
} from 'lucide-react';
import {
  getInstanceStatusMeta,
  InstanceDetailDialog,
  InstancePlanTime,
  NOTICE_STATUS_OPTIONS,
  REFINED_STATUS_LABELS,
  UPLOAD_STATUS_OPTIONS,
  useInstanceRoleLabel,
} from './InstanceDetailDialog';
import PendingReviewPanel from './PendingReviewPanel';
import { AdminScopeHeader } from './AdminScopeHeader';
import { isoWeekKey, weekOptions } from './periodOptions';
import { api, plainError } from '../../lib/api';
import { useAppStore } from '../../lib/store';
import { useToast } from '../../lib/toast';
import {
  InstanceStats,
  RefinedInstanceStatus,
  TaskInstanceItem,
} from '../../lib/types';

const PAGE_SIZE = 20;
type TemplateOption = { template_id: string; name: string; kind: string };
const fetchTemplateOptions = (url: string) => api.get<ListPage<TemplateOption>>(url);
type PeriodMode = 'day' | 'week' | 'month';

/* 2026-11-23 执行状态细分：全部类型下的三组（通用 / 通知提醒 / 上传任务） */
const COMMON_STATUS_OPTIONS = NOTICE_STATUS_OPTIONS.filter(
  (o) => o.value === 'push_pending' || o.value === 'cancelled',
);
const NOTICE_ONLY_OPTIONS = NOTICE_STATUS_OPTIONS.filter(
  (o) => o.value !== 'push_pending' && o.value !== 'cancelled',
);
const UPLOAD_ONLY_OPTIONS = UPLOAD_STATUS_OPTIONS.filter(
  (o) => o.value !== 'push_pending' && o.value !== 'cancelled',
);

function statusChoicesFor(kind: string) {
  if (kind === 'notice') return NOTICE_STATUS_OPTIONS;
  if (kind === 'upload') return UPLOAD_STATUS_OPTIONS;
  return [...COMMON_STATUS_OPTIONS, ...NOTICE_ONLY_OPTIONS, ...UPLOAD_ONLY_OPTIONS];
}

/* KPI 卡片配色（激活 / 常态 / 数字色），五种业务色 + 全部 */
const KPI_TONES: Record<string, { active: string; idle: string; label: string; value: string }> = {
  all: {
    active: 'bg-blue-50/60 border-blue-300 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-slate-300',
    label: 'text-slate-500',
    value: 'text-slate-900',
  },
  emerald: {
    active: 'bg-emerald-50/70 border-emerald-400 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-emerald-200',
    label: 'text-emerald-700',
    value: 'text-emerald-600',
  },
  blue: {
    active: 'bg-blue-50/80 border-blue-400 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-blue-200',
    label: 'text-blue-700',
    value: 'text-blue-600',
  },
  amber: {
    active: 'bg-amber-50/70 border-amber-400 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-amber-200',
    label: 'text-amber-700',
    value: 'text-amber-600',
  },
  slate: {
    active: 'bg-slate-100 border-slate-400 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-slate-300',
    label: 'text-slate-600',
    value: 'text-slate-700',
  },
  rose: {
    active: 'bg-rose-50/70 border-rose-400 shadow-2xs',
    idle: 'bg-white border-slate-200/90 hover:border-rose-200',
    label: 'text-rose-700',
    value: 'text-rose-600',
  },
};

function getTodayDateString(): string {
  const d = new Date();
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export const InstancesView: React.FC = () => {
  const { roles, refreshStats, platform, isSuperAdmin, ownerFilter, setOwnerFilter, adminAccounts } = useAppStore();
  const toast = useToast();

  // 筛选条件：按日期（默认今天）、按角色、按任务类型、按执行状态、按用户名/手机号
  const [roleFilter, setRoleFilter] = useState<string>('');
  const [kindFilter, setKindFilter] = useState<string>('');
  const [statusFilter, setStatusFilter] = useState<string>('');

  /* 2026-11-23 执行状态细分与联动：
     · 状态下拉随任务类型切换（通知 6 项 / 上传 9 项 / 全部类型三组 optgroup）；
     · KPI 卡片与下拉同源（stats.refined 计数），点击卡片组合筛选。 */
  const statusChoices = useMemo(() => statusChoicesFor(kindFilter), [kindFilter]);
  const activeStatusLabel = useMemo(() => {
    if (!statusFilter) return '';
    if (statusChoices.some((o) => o.value === statusFilter)) return '';
    return statusFilter
      .split(',')
      .map((v) => REFINED_STATUS_LABELS[v] || v)
      .filter(Boolean)
      .join(' + ');
  }, [statusFilter, statusChoices]);

  const handleKindChange = (value: string) => {
    setKindFilter(value);
    // 切换任务类型后，当前细分状态可能不再适用（如通知类下没有「已驳回」）→ 清空状态筛选
    if (!statusFilter) return;
    const offerable = new Set(statusChoicesFor(value).map((o) => o.value));
    if (!statusFilter.split(',').every((v) => offerable.has(v as RefinedInstanceStatus))) {
      setStatusFilter('');
    }
  };
  const [phoneFilter, setPhoneFilter] = useState<string>('');
  const [searchQuery, setSearchQuery] = useState('');
  const [periodMode, setPeriodMode] = useState<PeriodMode>('day');
  const [dayFilter, setDayFilter] = useState(getTodayDateString);
  const [cycleFilter, setCycleFilter] = useState('');
  const today = getTodayDateString();
  const currentWeek = isoWeekKey(today);
  const periodKeyFilter = periodMode === 'day' ? dayFilter : cycleFilter;

  /* 2026-10-28 新增：任务名称筛选（下拉 + 内置搜索）
     —— 模板多了以后纯下拉翻不动，所以做成「可搜索的 combobox」，选中即筛选 template_id。 */
  const [templateFilter, setTemplateFilter] = useState<string>('');
  const [templateLabel, setTemplateLabel] = useState<string>('');
  const [tplPickerOpen, setTplPickerOpen] = useState<boolean>(false);
  const [tplKeyword, setTplKeyword] = useState<string>('');
  const templateParams = new URLSearchParams({ platform, names_only: '1', size: '40', q: tplKeyword.trim() });
  if (isSuperAdmin && ownerFilter !== 'all') templateParams.set('owner_id', ownerFilter);
  const templateOptions = useLoadMore(tplPickerOpen ? `/api/admin/templates?${templateParams}` : '', fetchTemplateOptions, 0, 180);
  const templateInput = useRef<HTMLInputElement>(null);
  const needsTemplate = periodMode !== 'day' && !templateFilter;

  // 分页状态 (P1-4: page & size=20)
  const [page, setPage] = useState<number>(1);
  const [total, setTotal] = useState<number>(0);
  const [items, setItems] = useState<TaskInstanceItem[]>([]);
  const [localStats, setLocalStats] = useState<InstanceStats | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [exporting, setExporting] = useState(false);
  const requestId = useRef(0);
  const [detailId, setDetailId] = useState<number | null>(null);
  const roleLabel = useInstanceRoleLabel();
  const filterQuery = new URLSearchParams({ platform });
  if (statusFilter) filterQuery.set('status', statusFilter);
  if (kindFilter) filterQuery.set('kind', kindFilter);
  if (roleFilter) filterQuery.set('role_id', roleFilter);
  if (searchQuery) filterQuery.set('q', searchQuery);
  if (periodKeyFilter) filterQuery.set('period_key', periodKeyFilter);
  if (templateFilter) filterQuery.set('template_id', templateFilter);
  if (ownerFilter) filterQuery.set('owner_id', ownerFilter);
  const filterQueryText = filterQuery.toString();

  const loadData = useCallback(
    async (targetPage: number) => {
      const id = ++requestId.current;
      if (needsTemplate) {
        setItems([]);
        setTotal(0);
        setPage(1);
        setLocalStats(null);
        setLoading(false);
        return;
      }
      setLoading(true);
      try {
        const qs = new URLSearchParams(filterQueryText);
        qs.set('page', String(targetPage));
        qs.set('size', String(PAGE_SIZE));

        const [listRes, statRes] = await Promise.all([
          api.get<{ ok: boolean; total: number; page: number; size: number; items: TaskInstanceItem[] }>(
            `/api/admin/instances?${qs.toString()}`,
          ),
          api.get<InstanceStats>(`/api/admin/instances/stats?${filterQueryText}`),
        ]);
        if (id !== requestId.current) return;
        setItems(listRes.items || []);
        setTotal(listRes.total || 0);
        setPage(listRes.page || targetPage);
        setLocalStats(statRes);
      } catch (err) {
        if (id === requestId.current) toast.error(err instanceof Error ? plainError(err.message) : '加载任务实例列表失败');
      } finally {
        if (id === requestId.current) setLoading(false);
      }
    },
    [filterQueryText, needsTemplate, toast],
  );

  useEffect(() => {
    void loadData(1);
    return () => { requestId.current += 1; };
  }, [loadData]);

  /* 2026-10-28：关键字搜索改为实时（防抖 400ms），取消「查询」按钮 */
  useEffect(() => {
    const timer = window.setTimeout(() => setSearchQuery(phoneFilter.trim()), 400);
    return () => window.clearTimeout(timer);
  }, [phoneFilter]);

  useEffect(() => { setTemplateFilter(''); setTemplateLabel(''); setTplPickerOpen(false); }, [platform, ownerFilter]);
  const filteredTemplateOptions = templateOptions.data?.items ?? [];

  const handlePickTemplate = (opt: { id: string; name: string } | null) => {
    const id = opt ? opt.id : '';
    setTemplateFilter(id);
    setTemplateLabel(opt ? opt.name : '');
    setTplPickerOpen(false);
    setTplKeyword('');
  };

  const handlePeriodMode = (mode: PeriodMode) => {
    setPeriodMode(mode);
    if (mode !== 'day') setCycleFilter(mode === 'week' ? currentWeek : today.slice(0, 7));
  };

  const handleSearch = (e: React.FormEvent) => {
    e.preventDefault();
    const query = phoneFilter.trim();
    if (query === searchQuery) void loadData(1);
    else setSearchQuery(query);
  };

  const handleResetFilters = () => {
    const todayStr = getTodayDateString();
    setStatusFilter('');
    setKindFilter('');
    setRoleFilter('');
    setPhoneFilter('');
    setSearchQuery('');
    setPeriodMode('day');
    setDayFilter(todayStr);
    setTemplateFilter('');
    setTemplateLabel('');
    setTplKeyword('');
    setTplPickerOpen(false);
    toast.info('已重置所有筛选条件（日期已恢复为今天）。', '筛选已重置');
  };

  async function exportCsv() {
    setExporting(true);
    try {
      const response = await fetch(`/api/admin/instances/export?${filterQueryText}`, { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.error?.message || `导出失败（HTTP ${response.status}）`);
      }
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = '任务实例.csv';
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '导出任务实例失败');
    } finally {
      setExporting(false);
    }
  }

  const [pendingRefresh, setPendingRefresh] = useState(0);
  const handlePendingChanged = useCallback(() => {
    setPendingRefresh((n) => n + 1);
    void Promise.all([loadData(page), refreshStats()]);
  }, [loadData, page, refreshStats]);

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="space-y-4">
      {/* 顶部标题与管理员视角（统一标准组件） */}
      <AdminScopeHeader
        title="任务实例与审核"
        badge="执行跟踪与上传审核"
        description="支持按任务类型（通知提醒 / 上传任务）筛选查看执行记录，对需审核的上传任务进行通过或驳回。"
      />

      {/* 统计指标卡片（2026-11-23：随任务类型联动，点击卡片组合筛选；计数与下拉同源） */}
      {!needsTemplate && localStats && (() => {
        const refined = localStats.refined ?? {};
        const r = (k: RefinedInstanceStatus) => refined[k] || 0;
        const cards: Array<{ label: string; count: number; status: string; tone: keyof typeof KPI_TONES }> =
          kindFilter === 'notice'
            ? [
                { label: '全部任务实例', count: localStats.total, status: '', tone: 'all' },
                { label: '已送达', count: r('sent'), status: 'sent', tone: 'blue' },
                { label: '待回复', count: r('await_reply'), status: 'await_reply', tone: 'amber' },
                { label: '已回复', count: r('replied'), status: 'replied', tone: 'emerald' },
                { label: '未送达 / 已取消', count: r('notice_expired') + r('cancelled'), status: 'notice_expired,cancelled', tone: 'slate' },
              ]
            : kindFilter === 'upload'
              ? [
                  { label: '全部任务实例', count: localStats.total, status: '', tone: 'all' },
                  { label: '待推送 / 待上传', count: r('push_pending') + r('upload_pending'), status: 'push_pending,upload_pending', tone: 'slate' },
                  { label: '已完成（含代交）', count: r('done') + r('done_admin'), status: 'done,done_admin', tone: 'emerald' },
                  { label: '已提交（待审核）', count: r('reviewing'), status: 'reviewing', tone: 'blue' },
                  { label: '已驳回 / 已逾期 / 已失效', count: r('rejected') + r('overdue') + r('expired'), status: 'rejected,overdue,expired', tone: 'rose' },
                ]
              : [
                  { label: '全部任务实例', count: localStats.total, status: '', tone: 'all' },
                  { label: '已完成 / 已送达', count: r('done') + r('done_admin') + r('sent') + r('replied'), status: 'done,done_admin,sent,replied', tone: 'emerald' },
                  { label: '待推送 / 待上传', count: r('push_pending') + r('upload_pending'), status: 'push_pending,upload_pending', tone: 'slate' },
                  { label: '已提交（待审核）', count: r('reviewing'), status: 'reviewing', tone: 'blue' },
                  { label: '已驳回 / 已逾期', count: r('rejected') + r('overdue'), status: 'rejected,overdue', tone: 'rose' },
                ];
        return (
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
            {cards.map((card) => {
              const tone = KPI_TONES[card.tone];
              const active = statusFilter === card.status;
              return (
                <div
                  key={card.label}
                  onClick={() => setStatusFilter(card.status)}
                  className={`p-3.5 rounded-2xl border cursor-pointer transition-all ${active ? tone.active : tone.idle}`}
                >
                  <div className={`text-xs font-medium ${tone.label}`}>{card.label}</div>
                  <div className={`text-xl font-bold font-mono mt-1 ${tone.value}`}>{card.count}</div>
                </div>
              );
            })}
          </div>
        );
      })()}

      {/* 2026-10-30 审核待办：跨日期聚合「用户提交待审 + 补交申请待审」，无待办时整卡不渲染 */}
      <PendingReviewPanel
        refreshToken={pendingRefresh}
        platform={platform}
        onOpenDetail={setDetailId}
        onChanged={handlePendingChanged}
      />

      {/* 筛选工具栏 + 表格 + 分页 */}
      <div className="bg-white rounded-2xl border border-slate-200/90 shadow-2xs">
        <form
          onSubmit={handleSearch}
          className="p-4 border-b border-slate-100 flex flex-wrap items-center gap-2.5 text-xs"
        >
          <div className="flex items-center gap-1.5 bg-slate-50 border border-slate-200 rounded-xl px-3 py-1.5">
            <Calendar className="w-3.5 h-3.5 text-blue-600 shrink-0" />
            <select aria-label="日期筛选方式" value={periodMode}
              onChange={(e) => handlePeriodMode(e.target.value as PeriodMode)}
              className="bg-transparent text-slate-700 font-medium outline-none cursor-pointer">
              <option value="day">按日查看</option>
              <option value="week">按归属周</option>
              <option value="month">按归属月</option>
            </select>
            {periodMode === 'week' ? (
              <select aria-label="选择归属周" value={cycleFilter} onChange={(e) => setCycleFilter(e.target.value)}
                className="bg-transparent font-mono text-slate-800 font-semibold outline-none cursor-pointer">
                {weekOptions(currentWeek).map((week) => <option key={week.key} value={week.key}>{week.label}</option>)}
              </select>
            ) : periodMode === 'month' ? (
              <input type="month" aria-label="选择归属月" value={cycleFilter}
                onChange={(e) => { if (e.target.value) setCycleFilter(e.target.value); }}
                className="bg-transparent font-mono text-slate-800 font-semibold outline-none cursor-pointer" />
            ) : (
              <input type="date" aria-label="选择任务日期" value={dayFilter} onChange={(e) => setDayFilter(e.target.value)}
                className="bg-transparent font-mono text-slate-800 font-semibold outline-none cursor-pointer" />
            )}
          </div>

          {/* 0.5 按任务名称查询（下拉 + 内置搜索，2026-10-28 新增） */}
          <div className="relative">
            <div className="flex items-center gap-1.5 bg-slate-50 border border-slate-200 rounded-xl px-3 py-1.5">
              <ListFilter className="w-3.5 h-3.5 text-slate-400 shrink-0" />
              <input
                ref={templateInput}
                aria-label="按任务名称筛选"
                aria-required={periodMode !== 'day'}
                value={tplPickerOpen ? tplKeyword : templateLabel}
                placeholder={needsTemplate ? '请选择任务名称' : '全部任务名称'}
                onChange={(e) => {
                  setTplKeyword(e.target.value);
                  if (!tplPickerOpen) setTplPickerOpen(true);
                }}
                onFocus={() => {
                  setTplPickerOpen(true);
                  setTplKeyword('');
                }}
                onBlur={() => window.setTimeout(() => setTplPickerOpen(false), 150)}
                className="bg-transparent text-slate-700 font-medium outline-none w-36 placeholder:text-slate-400"
              />
              {templateFilter && (
                <button
                  type="button"
                  aria-label="清除任务名称筛选"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => handlePickTemplate(null)}
                  className="text-slate-400 hover:text-rose-500 cursor-pointer"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
            {tplPickerOpen && (
              <div className="absolute left-0 top-full z-30 mt-1 w-64 max-h-64 overflow-auto bg-white border border-slate-200 rounded-xl shadow-lg py-1">
                <div className="px-3 py-1.5 text-[10px] text-slate-400 font-semibold flex items-center gap-1">
                  <Search className="w-3 h-3" /> 输入关键字即可搜索任务名称
                </div>
                <button
                  type="button"
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => handlePickTemplate(null)}
                  className="w-full text-left px-3 py-1.5 text-xs text-slate-600 hover:bg-slate-50 cursor-pointer"
                >
                  全部任务名称
                </button>
                {filteredTemplateOptions.map((o) => (
                  <button
                    key={o.template_id}
                    type="button"
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => handlePickTemplate({ id: o.template_id, name: o.name })}
                    className={`w-full text-left px-3 py-1.5 text-xs hover:bg-slate-50 cursor-pointer flex items-center justify-between gap-2 ${
                      templateFilter === o.template_id ? 'text-blue-700 font-semibold' : 'text-slate-700'
                    }`}
                  >
                    <span className="truncate">{o.name}</span>
                    <span className="shrink-0 text-[10px] text-slate-400">
                      {o.kind === 'notice' ? '通知' : '上传'}
                    </span>
                  </button>
                ))}
                {filteredTemplateOptions.length === 0 && !templateOptions.error && (
                  <div className="px-3 py-2 text-xs text-slate-400">{templateOptions.loading ? '正在搜索…' : '没有匹配的任务名称'}</div>
                )}
                {templateOptions.data?.has_more && <button type="button" disabled={templateOptions.loading}
                  onMouseDown={(event) => event.preventDefault()} onClick={templateOptions.loadMore}
                  className="w-full px-3 py-2 text-left text-xs font-semibold text-blue-700 disabled:opacity-50">加载更多任务</button>}
                {templateOptions.error && <button type="button" onMouseDown={(event) => event.preventDefault()}
                  onClick={templateOptions.retry} className="w-full px-3 py-2 text-left text-xs text-red-700">{templateOptions.error} · 重试</button>}
              </div>
            )}
          </div>

          {/* 1. 按角色查询 */}
          <div className="flex items-center gap-1.5 bg-slate-50 border border-slate-200 rounded-xl px-3 py-1.5">
            <Users className="w-3.5 h-3.5 text-slate-400" />
            <select
              value={roleFilter}
              onChange={(e) => setRoleFilter(e.target.value)}
              className="bg-transparent text-slate-700 font-medium outline-none cursor-pointer"
            >
              <option value="">全部业务角色</option>
              {roles.map((r) => (
                <option key={r.role_id} value={r.role_id}>
                  {r.role_name}
                </option>
              ))}
            </select>
          </div>

          {/* 2. 按任务类型查询（状态下拉随它联动，2026-11-23） */}
          <select
            value={kindFilter}
            onChange={(e) => handleKindChange(e.target.value)}
            className="bg-slate-50 border border-slate-200 rounded-xl px-3 py-2 text-slate-700 font-medium outline-none focus:bg-white focus:border-blue-500 cursor-pointer"
          >
            <option value="">全部任务类型</option>
            <option value="notice">通知提醒</option>
            <option value="upload">上传任务（H5链接反馈）</option>
          </select>

          {/* 3. 按执行状态细分查询：通知 6 项 / 上传 9 项 / 全部类型三组 optgroup */}
          <select
            aria-label="执行状态"
            value={activeStatusLabel ? '' : statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="bg-slate-50 border border-slate-200 rounded-xl px-3 py-2 text-slate-700 font-medium outline-none focus:bg-white focus:border-blue-500 cursor-pointer"
          >
            <option value="">全部执行状态</option>
            {kindFilter === '' ? (
              <>
                <optgroup label="通用">
                  {COMMON_STATUS_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                </optgroup>
                <optgroup label="通知提醒">
                  {NOTICE_ONLY_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                </optgroup>
                <optgroup label="上传任务">
                  {UPLOAD_ONLY_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                </optgroup>
              </>
            ) : (
              statusChoices.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)
            )}
          </select>
          {activeStatusLabel && (
            <button type="button" onClick={() => setStatusFilter('')} aria-label={`清除筛选：${activeStatusLabel}`}
              className="inline-flex items-center gap-1 rounded-lg bg-blue-50 px-2 py-1 font-medium text-blue-700 hover:bg-blue-100">
              {activeStatusLabel}<X className="h-3.5 w-3.5" />
            </button>
          )}

          <input
            type="text"
            value={phoneFilter}
            onChange={(e) => setPhoneFilter(e.target.value)}
            placeholder="搜索用户名或手机号…"
            className="bg-slate-50 border border-slate-200 rounded-xl px-3 py-2 text-slate-800 outline-none focus:bg-white focus:border-blue-500 w-44"
          />

          <button
            type="button"
            onClick={exportCsv}
            disabled={needsTemplate || exporting || loading || !total || phoneFilter.trim() !== searchQuery}
            className="px-3 py-2 bg-slate-100 hover:bg-slate-200 text-slate-600 font-medium rounded-xl inline-flex items-center gap-1 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
          >
            <Download className="w-3.5 h-3.5" />
            <span>{exporting ? '正在导出…' : '导出 CSV'}</span>
          </button>
          <button
            type="button"
            onClick={handleResetFilters}
            className="px-3 py-2 bg-slate-100 hover:bg-slate-200 text-slate-600 font-medium rounded-xl inline-flex items-center gap-1 cursor-pointer"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>重置</span>
          </button>
        </form>

        {/* 实例列表表格 */}
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="bg-slate-50/80 border-b border-slate-200/80 text-[11px] font-bold text-slate-500">
                <th className="py-3.5 px-4 whitespace-nowrap">任务名称</th>
                <th className="py-3.5 px-3 whitespace-nowrap">任务类型</th>
                <th className="py-3.5 px-3 whitespace-nowrap">所属角色</th>
                <th className="py-3.5 px-3 whitespace-nowrap">执行人</th>
                <th className="py-3.5 px-3 whitespace-nowrap">执行 / 完成时间</th>
                <th className="py-3.5 px-3 whitespace-nowrap">当前状态</th>
                <th className="py-3.5 px-4 text-right whitespace-nowrap">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 text-xs">
              {needsTemplate ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-slate-500">
                    <p role="status">选择任务后，即可查看所选{periodMode === 'week' ? '周' : '月'}的实例和补发批次。</p>
                    <button type="button" onClick={() => templateInput.current?.focus()}
                      className="mt-2 rounded-lg bg-blue-50 px-3 py-1.5 font-medium text-blue-700 hover:bg-blue-100">
                      选择任务名称
                    </button>
                  </td>
                </tr>
              ) : loading ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-slate-400">
                    正在加载任务实例数据…
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-slate-400">
                    {kindFilter === 'notice' && periodMode === 'day' ? (
                      <div className="space-y-1">
                        <div className="font-semibold text-slate-500">该日期暂无通知提醒实例</div>
                        <div className="text-[11px]">
                          通知提醒实例会在当天首次调度时按人生成（状态「待推送」），到点送达后变「已送达 / 待回复」，成员确认后变「已回复」；
                          若模板当天被停用或成员为空则不会生成。
                        </div>
                      </div>
                    ) : (
                      '当前筛选条件下暂无任务实例。'
                    )}
                  </td>
                </tr>
              ) : (
                items.map((inst) => {
                  const statusMeta = getInstanceStatusMeta(inst);
                  const roleName = roleLabel(inst);
                  const isNotice = inst.kind === 'notice';

                  return (
                    <tr key={inst.id} className="hover:bg-slate-50/60 transition-colors">
                      {/* 1. 任务名称（2026-10-28 去掉前面的实例序号徽标，业务方要求不要） */}
                      <td className="py-4 px-4 whitespace-nowrap">
                        <div>
                          <span className="font-bold text-slate-900 text-xs">{inst.template_name}</span>
                          {periodMode !== 'day' && (
                            <div className="mt-1 font-mono text-[10px] text-slate-500" title="归属周期与补发批次">
                              {inst.period_key}
                            </div>
                          )}
                          {isSuperAdmin && (inst.owner_display_name || inst.owner_username) && (
                            <div className="mt-1">
                              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-violet-50 text-violet-700 border border-violet-200/60 text-[10px] font-medium">
                                创建人：{inst.owner_display_name || inst.owner_username}
                              </span>
                            </div>
                          )}
                        </div>
                      </td>

                      {/* 2. 任务类型 */}
                      <td className="py-4 px-3 whitespace-nowrap">
                        {isNotice ? (
                          <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border bg-amber-50 text-amber-700 border-amber-200 text-xs font-semibold">
                            <Bell className="w-3.5 h-3.5 shrink-0" />
                            <span>通知提醒</span>
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border bg-blue-50 text-blue-700 border-blue-200 text-xs font-semibold">
                            <Smartphone className="w-3.5 h-3.5 shrink-0" />
                            <span>上传任务</span>
                          </span>
                        )}
                      </td>

                      {/* 3. 所属角色 */}
                      <td className="py-4 px-3 whitespace-nowrap">
                        <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-100 text-slate-700 font-semibold text-xs">
                          <Users className="w-3.5 h-3.5 text-blue-600 shrink-0" />
                          <span>{roleName}</span>
                        </span>
                      </td>

                      {/* 4. 执行人（用户名 + 手机号单行展示） */}
                      <td className="py-4 px-3 whitespace-nowrap">
                        <div className="flex items-center gap-2">
                          <span className="font-bold text-slate-900">{inst.member_name_snap}</span>
                          <span className="font-mono text-slate-500">{inst.phone}</span>
                        </div>
                      </td>

                      {/* 5. 执行时间：模板计划时刻，已到达加粗、未到达置灰 */}
                      <td className="py-4 px-3 font-mono text-xs whitespace-nowrap">
                        <InstancePlanTime inst={inst} />
                      </td>

                      {/* 6. 当前状态 */}
                      <td className="py-4 px-3 whitespace-nowrap">
                        <div className="flex items-center gap-2">
                          <span
                            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-semibold ${statusMeta.className}`}
                          >
                            {statusMeta.icon}
                            <span>{statusMeta.label}</span>
                          </span>
                          {inst.reject_reason && (
                            <span className="text-[11px] text-rose-600 font-medium truncate max-w-[160px]">
                              原因：{inst.reject_reason}
                            </span>
                          )}
                          {/* 2026-11-23：管理员代交升级为细分状态徽章「已完成（管理员代交）」，
                              不再额外挂轻量小标，列表/详情/筛选三处口径统一。 */}
                        </div>
                      </td>

                      {/* 7. 操作列：2026-10-28 按业务方要求只留「详情」，
                             待提醒/通知已送达/通过/驳回等统统挪进详情弹窗里操作 */}
                      <td className="py-4 px-4 text-right whitespace-nowrap">
                        <div className="inline-flex items-center justify-end gap-2">
                          <button
                            onClick={() => setDetailId(inst.id)}
                            className="px-3 py-1.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-semibold text-xs inline-flex items-center gap-1 cursor-pointer transition-colors whitespace-nowrap shrink-0"
                          >
                            <Eye className="w-3.5 h-3.5 shrink-0" />
                            <span>详情</span>
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        {/* P1-4: 分页控件（上一页 / 下一页 + 当前页/总页，size=20） */}
        <div className={`${needsTemplate ? 'hidden' : 'flex'} px-4 py-3 bg-slate-50/70 border-t border-slate-100 flex-wrap items-center justify-between gap-3 rounded-b-2xl text-xs`}>
          <div className="text-slate-500">
            共 <strong className="text-slate-800">{total}</strong> 条任务实例 · 每页{' '}
            <strong className="text-slate-800">{PAGE_SIZE}</strong> 条
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={() => {
                if (page > 1) loadData(page - 1);
              }}
              disabled={page <= 1 || loading}
              className="px-3 py-1.5 rounded-xl bg-white border border-slate-200 hover:bg-slate-50 text-slate-700 font-semibold inline-flex items-center gap-1 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
            >
              <ChevronLeft className="w-3.5 h-3.5" />
              <span>上一页</span>
            </button>
            <span className="px-3 py-1.5 rounded-xl bg-white border border-slate-200 font-mono text-slate-700">
              第 <strong>{page}</strong> / <strong>{totalPages}</strong> 页
            </span>
            <button
              onClick={() => {
                if (page < totalPages) loadData(page + 1);
              }}
              disabled={page >= totalPages || loading}
              className="px-3 py-1.5 rounded-xl bg-white border border-slate-200 hover:bg-slate-50 text-slate-700 font-semibold inline-flex items-center gap-1 cursor-pointer disabled:opacity-45 disabled:cursor-not-allowed"
            >
              <span>下一页</span>
              <ChevronRight className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      </div>

      {detailId !== null && (
        <InstanceDetailDialog key={detailId} instanceId={detailId}
          onClose={() => setDetailId(null)} onChanged={handlePendingChanged} />
      )}
    </div>
  );
};
