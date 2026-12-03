import { useEffect, useState } from 'react';
import { api, plainError } from '../../lib/api';
import { DepartmentTree, type DeptTreeNode } from './DepartmentTree';

export interface ScopeDepartment { dept_id: string; path: string; name: string }
export interface ScopeMember { phone: string; name: string }
interface ActivatedMember extends ScopeMember { department_paths: string[] }
interface Options { departments: DeptTreeNode[]; members: ActivatedMember[] }
interface Props {
  endpoint: string;
  departments: ScopeDepartment[];
  members: ScopeMember[];
  disabled: boolean;
  onChange: (departments: ScopeDepartment[], members: ScopeMember[]) => void;
}

const PAGE = 30;

export function KnowledgeScopeOptions({ endpoint, departments, members, disabled, onChange }: Props) {
  const [options, setOptions] = useState<Options | null>(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(PAGE);

  useEffect(() => {
    let active = true;
    void api.get<Options>(endpoint + '/scope-options').then(result => {
      if (active) setOptions(result);
    }).catch(err => {
      if (active) setError(plainError((err as Error).message));
    });
    return () => { active = false; };
  }, [endpoint, retry]);

  if (error) return <p role="alert" className="text-sm text-rose-700">{error}{' '}
    <button type="button" className="underline" onClick={() => { setError(''); setRetry(n => n + 1); }}>重试</button>
  </p>;
  if (!options) return <p role="status" className="text-sm text-slate-600">正在读取已激活名册…</p>;

  const keyword = query.trim().toLowerCase();
  const checked = new Set(departments.map(department => department.path));
  const selectedPhones = new Set(members.map(member => member.phone));
  const matches = options.members.filter(member =>
    member.name.toLowerCase().includes(keyword) || member.phone.includes(keyword)
    || member.department_paths.some(path => path.toLowerCase().includes(keyword)));
  return (
    <fieldset disabled={disabled} className="grid gap-3 sm:grid-cols-2">
      <section className="min-w-0 rounded-xl border border-slate-200 p-3">
        <h4 className="mb-2 text-xs font-semibold text-slate-900">部门架构</h4>
        {options.departments.length ? <div className="max-h-64 overflow-y-auto">
          <DepartmentTree nodes={options.departments} checkedPaths={checked} onSelect={path => {
            const next = checked.has(path) ? departments.filter(department => department.path !== path)
              : [...departments, { dept_id: path, path, name: path.split('/').at(-1) || path }];
            onChange(next, members);
          }} />
        </div> : <p className="text-xs text-slate-500">已激活成员暂无部门数据。</p>}
      </section>
      <section className="min-w-0 rounded-xl border border-slate-200 p-3">
        <h4 className="mb-2 text-xs font-semibold text-slate-900">已激活成员</h4>
        <input type="search" aria-label="搜索已激活成员" placeholder="搜索姓名、手机号或部门" value={query}
          className="mb-2 w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs"
          onChange={event => { setQuery(event.target.value); setLimit(PAGE); }} />
        <div className="max-h-56 divide-y divide-slate-100 overflow-y-auto">
          {matches.slice(0, limit).map(({ phone, name, department_paths }) => (
            <label key={phone} className="flex items-start gap-2 px-1 py-2 text-xs hover:bg-slate-50">
              <input type="checkbox" className="mt-0.5" checked={selectedPhones.has(phone)} aria-label={`选择 ${name}`}
                onChange={() => onChange(departments, selectedPhones.has(phone)
                  ? members.filter(member => member.phone !== phone) : [...members, { phone, name }])} />
              <span className="min-w-0 flex-1">
                <span className="font-semibold text-slate-800">{name}</span>
                <span className="ml-2 text-slate-500">{phone.slice(0, 3)}****{phone.slice(-4)}</span>
                <span className="block break-words text-slate-500">{department_paths.join('、') || '未分配部门'}</span>
              </span>
            </label>
          ))}
          {!matches.length && <p className="py-2 text-xs text-slate-500">{keyword ? '没有匹配的成员。' : '暂无已激活成员。'}</p>}
          {limit < matches.length && <button type="button" className="w-full py-2 text-xs font-semibold text-blue-700"
            onClick={() => setLimit(count => count + PAGE)}>显示更多成员（{limit}/{matches.length}）</button>}
        </div>
      </section>
    </fieldset>
  );
}
