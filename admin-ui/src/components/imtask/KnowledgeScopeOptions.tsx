import { useEffect, useState } from 'react';
import { api, plainError } from '../../lib/api';
import { DepartmentTree, type DeptTreeNode } from './DepartmentTree';

export interface ScopeDepartment { dept_id: string; path: string; name: string }
export interface ScopeRole { role_id: string; name: string; owner_name?: string }
export interface ScopeMember { phone: string; name: string }
interface RoleOption extends ScopeRole { owner_id: number; owner_name: string; member_count: number }
interface Options { departments: DeptTreeNode[]; roles: RoleOption[] }
interface Props {
  endpoint: string;
  departments: ScopeDepartment[];
  roles: ScopeRole[];
  disabled: boolean;
  onChange: (departments: ScopeDepartment[], roles: ScopeRole[]) => void;
}

const PAGE = 30;

export function KnowledgeScopeOptions({ endpoint, departments, roles, disabled, onChange }: Props) {
  const [options, setOptions] = useState<Options | null>(null);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(PAGE);

  useEffect(() => {
    let active = true;
    void api.get<Options>(endpoint + '/scope-options').then(result => {
      if (active) setOptions({ departments: result.departments ?? [], roles: result.roles ?? [] });
    }).catch(err => {
      if (active) setError(plainError((err as Error).message));
    });
    return () => { active = false; };
  }, [endpoint, retry]);

  if (error) return <p role="alert" className="text-sm text-rose-700">{error}{' '}
    <button type="button" className="underline" onClick={() => { setError(''); setRetry(n => n + 1); }}>重试</button>
  </p>;
  if (!options) return <p role="status" className="text-sm text-slate-600">正在读取部门架构与角色分组…</p>;

  const keyword = query.trim().toLowerCase();
  const checked = new Set(departments.map(department => department.path));
  const selectedRoleIds = new Set(roles.map(role => role.role_id));
  const matches = options.roles.filter(role =>
    role.name.toLowerCase().includes(keyword)
    || (role.owner_name || '').toLowerCase().includes(keyword));
  return (
    <fieldset disabled={disabled} className="grid gap-3 sm:grid-cols-2">
      <section className="min-w-0 rounded-xl border border-slate-200 p-3">
        <h4 className="mb-2 text-xs font-semibold text-slate-900">部门架构</h4>
        {options.departments.length ? <div className="max-h-64 overflow-y-auto">
          <DepartmentTree nodes={options.departments} checkedPaths={checked} onSelect={path => {
            const next = checked.has(path) ? departments.filter(department => department.path !== path)
              : [...departments, { dept_id: path, path, name: path.split('/').at(-1) || path }];
            onChange(next, roles);
          }} />
        </div> : <p className="text-xs text-slate-500">已激活成员暂无部门数据。</p>}
      </section>
      <section className="min-w-0 rounded-xl border border-slate-200 p-3">
        <h4 className="mb-2 text-xs font-semibold text-slate-900">角色分组</h4>
        <input type="search" aria-label="搜索角色分组" placeholder="搜索角色名称或归属管理员" value={query}
          className="mb-2 w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs"
          onChange={event => { setQuery(event.target.value); setLimit(PAGE); }} />
        <div className="max-h-56 divide-y divide-slate-100 overflow-y-auto">
          {matches.slice(0, limit).map(role => (
            <label key={role.role_id} className="flex items-start gap-2 px-1 py-2 text-xs hover:bg-slate-50">
              <input type="checkbox" className="mt-0.5" checked={selectedRoleIds.has(role.role_id)} aria-label={`选择 ${role.name}`}
                onChange={() => onChange(departments, selectedRoleIds.has(role.role_id)
                  ? roles.filter(item => item.role_id !== role.role_id)
                  : [...roles, { role_id: role.role_id, name: role.name, owner_name: role.owner_name }])} />
              <span className="min-w-0 flex-1">
                <span className="flex items-center justify-between gap-2">
                  <span className="truncate font-semibold text-slate-800">{role.name}</span>
                  <span className="shrink-0 text-slate-500">{role.member_count} 人</span>
                </span>
                <span className="block truncate text-slate-500">
                  归属管理员：{role.owner_name || '未标注'}
                </span>
              </span>
            </label>
          ))}
          {!matches.length && <p className="py-2 text-xs text-slate-500">{keyword ? '没有匹配的角色分组。' : '暂无分级管理员创建的角色分组。'}</p>}
          {limit < matches.length && <button type="button" className="w-full py-2 text-xs font-semibold text-blue-700"
            onClick={() => setLimit(count => count + PAGE)}>显示更多角色分组（{limit}/{matches.length}）</button>}
        </div>
      </section>
    </fieldset>
  );
}
