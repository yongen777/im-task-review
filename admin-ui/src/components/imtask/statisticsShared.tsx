import React, { useEffect, useState } from 'react';
import { Paperclip } from 'lucide-react';
import { api, plainError } from '../../lib/api';
import type { TaskInstanceItem } from '../../lib/types';
import type { DeptTreeNode } from './DepartmentTree';

export interface TreeNode {
  path: string;
  name: string;
  depth: number;
  count: number;
}

export interface PeriodicKpis {
  total: number;
  push_success: number;
  push_failed: number;
  done: number;
  not_done: number;
  rate: number;
  pending_review: number;
  approved: number;
  pending: number;
  rejected: number;
  overdue: number;
}

export interface SubmissionContent {
  fields: Array<{ key: string; label: string; value: string }>;
  note: string;
  attachments: Array<{ ref: string; file_name: string; is_image: boolean; url: string }>;
}

export interface RowItem {
  id?: number;
  instance_id?: number;
  submission_id?: number;
  phone: string;
  name: string;
  dept_path: string;
  status?: TaskInstanceItem['status'];
  instance_status?: TaskInstanceItem['status'];
  submitted_at: string | null;
  receipt_at?: string | null;
  receipt_text?: string | null;
  receipt_mode?: 'link' | 'text';
  content: SubmissionContent | null;
  late_submit?: boolean;
}

export function parentPath(path: string): string {
  return path.slice(0, Math.max(0, path.lastIndexOf('/')));
}

export function makeTree(nodes: TreeNode[]): DeptTreeNode[] {
  const branches = new Map<string, DeptTreeNode>();
  for (const node of nodes) branches.set(node.path, { ...node, children: [] });
  const roots: DeptTreeNode[] = [];
  for (const branch of branches.values()) {
    const parent = branches.get(parentPath(branch.path));
    (parent ? parent.children : roots).push(branch);
  }
  return roots;
}

export function usePanelQuery<T>(url: string, revision: number) {
  const [result, setResult] = useState<{ url: string; revision: number; data?: T; receivedAt?: Date; error?: string } | null>(null);
  useEffect(() => {
    if (!url) {
      setResult(null);
      return;
    }
    let active = true;
    api.get<T>(url).then(
      (data) => { if (active) setResult({ url, revision, data, receivedAt: new Date() }); },
      (error) => { if (active) setResult({ url, revision, error: plainError(error.message) }); },
    );
    return () => { active = false; };
  }, [url, revision]);
  const current = result?.url === url ? result : null;
  return { data: current?.data, receivedAt: current?.receivedAt, error: current?.revision === revision ? current?.error : undefined, loading: current?.revision !== revision };
}

/* 2026-11-20：以下常量/组件导出给「授权成员发布任务」只读监管面板（PortalTasksView）
   复用 —— 两块面板视觉与交互共用同一份实现，禁止各自漂移。 */
export const fieldClass = 'w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs text-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-500';
export const secondaryButton = 'inline-flex items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50';
export const panelClass = 'rounded-2xl border border-slate-200/90 bg-white shadow-2xs';

export function KpiCard({ label, value, hint, color = 'text-slate-900' }: {
  label: string; value: React.ReactNode; hint?: React.ReactNode; color?: string;
}) {
  return (
    <div className={panelClass + ' px-4 py-3.5'}>
      <div className="text-xs font-medium text-slate-600">{label}</div>
      <div className={'mt-1.5 text-2xl font-bold tracking-tight tabular-nums ' + color}>{value}</div>
      {hint && <div className="mt-1 text-xs text-slate-500">{hint}</div>}
    </div>
  );
}

export function SubmissionPreview({ content, onImageClick }: {
  content: SubmissionContent | null; onImageClick?: (source: { url: string; alt?: string }) => void;
}) {
  if (!content || !(content.fields.length || content.note || content.attachments.length)) {
    return <span className="text-slate-400">—</span>;
  }
  return (
    <div className="space-y-1.5">
      {content.fields.length > 0 && (
        <div className="line-clamp-2 break-all" title={content.fields.map((f) => f.label + ' ' + f.value).join('\n')}>
          {content.fields.map((f, index) => (
            <React.Fragment key={f.key}>
              {index > 0 && <span className="mx-1 text-slate-300">·</span>}
              <span className="text-slate-500">{f.label} </span><span className="font-medium text-slate-800">{f.value}</span>
            </React.Fragment>
          ))}
        </div>
      )}
      {content.note && <p className="line-clamp-2 whitespace-pre-wrap break-words text-slate-700" title={content.note}>{content.note}</p>}
      {content.attachments.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5">
          {content.attachments.slice(0, 4).map((a) => a.is_image ? (
            <button type="button" key={a.ref} title={a.file_name}
              onClick={() => onImageClick?.({ url: a.url, alt: a.file_name })}
              className="cursor-pointer">
              <img src={a.url} alt={a.file_name} loading="lazy" className="h-10 w-12 rounded border border-slate-200 object-cover hover:border-blue-500" />
            </button>
          ) : (
            <a key={a.ref} href={a.url + '?dl=1'} download={a.file_name} title={a.file_name}
              className="inline-flex max-w-full items-center gap-1 rounded-md bg-slate-100 px-2 py-1 text-blue-700 hover:bg-blue-50">
              <Paperclip className="h-3 w-3 shrink-0" /><span className="max-w-36 truncate">{a.file_name}</span>
            </a>
          ))}
          {content.attachments.length > 4 && <span className="text-slate-500">+{content.attachments.length - 4} 个附件</span>}
        </div>
      )}
    </div>
  );
}
