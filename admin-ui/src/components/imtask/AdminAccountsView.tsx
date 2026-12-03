import React, { useCallback, useEffect, useState } from 'react';
import {
  Shield,
  UserPlus,
  Key,
  Ban,
  CheckCircle2,
  Trash2,
  X,
  Lock,
  Settings2,
  Users,
  FileSpreadsheet,
  ClipboardCheck,
  Check,
} from 'lucide-react';
import { api, plainError } from '../../lib/api';
import { copyText } from '../../lib/clipboard';
import { useAppStore } from '../../lib/store';
import { useToast } from '../../lib/toast';
import { AdminAccountItem, OfficePlatform } from '../../lib/types';

const PLATFORM_LABELS: Record<OfficePlatform, string> = {
  zdxlz: '量子密信',
  wecom: '企业微信',
};

/* 角色分组的跨平台分布文本（仅作悬停注解：卡片主数值已是当前平台口径） */
function formatRolePlatforms(rp?: Record<string, number>): string {
  if (!rp) return '';
  const parts = (['zdxlz', 'wecom'] as OfficePlatform[])
    .filter((p) => (rp[p] || 0) > 0)
    .map((p) => `${PLATFORM_LABELS[p]} ${rp[p]}`);
  return parts.join(' · ');
}

export const AdminAccountsView: React.FC = () => {
  const toast = useToast();
  const { refreshAdminAccounts, platform } = useAppStore();
  const [accounts, setAccounts] = useState<AdminAccountItem[]>([]);
  const [loading, setLoading] = useState(true);

  // 开设分级管理员弹窗
  const [createOpen, setCreateOpen] = useState(false);
  const [newUsername, setNewUsername] = useState('');
  const [newDisplayName, setNewDisplayName] = useState('');
  const [newPhone, setNewPhone] = useState('');
  const [newPlatforms, setNewPlatforms] = useState<OfficePlatform[]>(['zdxlz']);
  const [creating, setCreating] = useState(false);

  // 编辑办公软件权限与名称弹窗
  const [editTarget, setEditTarget] = useState<AdminAccountItem | null>(null);
  const [editDisplayName, setEditDisplayName] = useState('');
  const [editPhone, setEditPhone] = useState('');
  const [editPlatforms, setEditPlatforms] = useState<OfficePlatform[]>(['zdxlz']);
  const [savingEdit, setSavingEdit] = useState(false);

  // 重置初始密码确认弹窗
  const [resetTarget, setResetTarget] = useState<AdminAccountItem | null>(null);
  const [resetting, setResetting] = useState(false);
  const [issuedPassword, setIssuedPassword] = useState<{ username: string; password: string } | null>(null);

  // 删除确认弹窗（2026-11-05 改级联语义：可选「先转移再删」；输入用户名确认；自动备份）
  const [deleteTarget, setDeleteTarget] = useState<AdminAccountItem | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [deleteMode, setDeleteMode] = useState<'purge' | 'transfer'>('transfer');
  const [deleteTransferTo, setDeleteTransferTo] = useState<number | null>(null);
  const [deleteConfirmInput, setDeleteConfirmInput] = useState('');

  const loadAccounts = useCallback(async () => {
    setLoading(true);
    try {
      /* 2026-11-06 平台口径：卡片统计（角色/成员/模板/今日实例）按当前办公软件过滤 */
      const res = await api.get<{ ok: boolean; items: AdminAccountItem[] }>(
        `/api/admin/accounts?platform=${platform}`,
      );
      setAccounts(res.items || []);
      await refreshAdminAccounts();
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '读取管理员列表失败');
    } finally {
      setLoading(false);
    }
  }, [toast, refreshAdminAccounts, platform]);

  useEffect(() => {
    void loadAccounts();
  }, [loadAccounts]);

  const toggleNewPlatform = (p: OfficePlatform) => {
    setNewPlatforms((prev) => (prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]));
  };

  const toggleEditPlatform = (p: OfficePlatform) => {
    setEditPlatforms((prev) => (prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]));
  };

  const handleCreateSubAdmin = async (e: React.FormEvent) => {
    e.preventDefault();
    const u = newUsername.trim();
    const d = newDisplayName.trim();
    const phone = newPhone.trim();
    if (!u || u.length < 2) {
      toast.warning('请输入至少 2 位字符的分级管理员账号名');
      return;
    }
    if (!d) {
      toast.warning('请填写管理员姓名');
      return;
    }
    if (!/^1[3-9]\d{9}$/.test(phone)) {
      toast.warning('请输入有效的 11 位管理员手机号');
      return;
    }
    if (newPlatforms.length === 0) {
      toast.warning('请至少勾选 1 个允许开通的办公软件权限');
      return;
    }
    setCreating(true);
    try {
      const result = await api.post<{ initial_password: string }>('/api/admin/accounts', {
        username: u,
        display_name: d,
        phone,
        allowed_platforms: newPlatforms,
      });
      setCreateOpen(false);
      setIssuedPassword({ username: u, password: result.initial_password });
      setNewUsername('');
      setNewDisplayName('');
      setNewPhone('');
      setNewPlatforms(['zdxlz']);
      await loadAccounts();
      toast.success(
        `已开设分级管理员「${d}」(${u})，首次登录需修改密码。`,
        '分级管理员已创建',
      );
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '开设分级管理员失败');
    } finally {
      setCreating(false);
    }
  };

  const openEditModal = (acc: AdminAccountItem) => {
    setEditTarget(acc);
    setEditDisplayName(acc.display_name || acc.username);
    setEditPhone(acc.phone || '');
    setEditPlatforms(
      Array.isArray(acc.allowed_platforms) && acc.allowed_platforms.length > 0
        ? [...acc.allowed_platforms]
        : ['zdxlz'],
    );
  };

  const handleSaveEdit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editTarget) return;
    if (editPlatforms.length === 0) {
      toast.warning('请至少保留 1 个办公软件权限');
      return;
    }
    setSavingEdit(true);
    try {
      await api.put(`/api/admin/accounts/${editTarget.id}`, {
        display_name: editDisplayName.trim() || editTarget.username,
        phone: editPhone.trim(),
        allowed_platforms: editPlatforms,
      });
      const targetName = editDisplayName.trim() || editTarget.username;
      setEditTarget(null);
      await loadAccounts();
      toast.success(
        `已更新「${targetName}」的办公软件权限（${editPlatforms.map((p) => PLATFORM_LABELS[p]).join(' + ')}）。`,
        '权限已保存',
      );
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '保存失败');
    } finally {
      setSavingEdit(false);
    }
  };

  const handleToggleEnabled = async (acc: AdminAccountItem) => {
    try {
      const next = !acc.enabled;
      await api.put(`/api/admin/accounts/${acc.id}`, { enabled: next });
      await loadAccounts();
      toast.success(
        next
          ? `已启用分级管理员「${acc.display_name}」(${acc.username})`
          : `已停用分级管理员「${acc.display_name}」(${acc.username})`,
      );
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '状态切换失败');
    }
  };

  const handleConfirmResetPassword = async () => {
    if (!resetTarget) return;
    setResetting(true);
    try {
      const result = await api.post<{ initial_password: string }>(`/api/admin/accounts/${resetTarget.id}/reset-password`);
      setIssuedPassword({ username: resetTarget.username, password: result.initial_password });
      const target = resetTarget;
      setResetTarget(null);
      await loadAccounts();
      toast.success(
        `已重置「${target.display_name}」(${target.username}) 的密码，下次登录需修改密码。`,
        '已重置为初始密码',
      );
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '重置密码失败');
    } finally {
      setResetting(false);
    }
  };

  const handleDeleteSubAdmin = async () => {
    if (!deleteTarget) return;
    if (deleteConfirmInput.trim() !== deleteTarget.username) {
      toast.warning('请输入该管理员的账号名以确认删除');
      return;
    }
    if (deleteMode === 'transfer' && !deleteTransferTo) {
      toast.warning('请选择接收数据的接替管理员');
      return;
    }
    setDeleting(true);
    try {
      const removed = deleteTarget;
      if (deleteMode === 'transfer') {
        await api.post(`/api/admin/accounts/${removed.id}/transfer`, { to_admin_id: deleteTransferTo });
        await api.delete(`/api/admin/accounts/${removed.id}`);
        toast.success(`已将名下数据移交后删除分级管理员「${removed.display_name}」(${removed.username})`);
      } else {
        const res = await api.delete<{ ok: boolean; deleted?: Record<string, number>; backup?: string }>(
          `/api/admin/accounts/${removed.id}`,
        );
        const moved = res.deleted || {};
        toast.success(
          `已级联删除「${removed.display_name}」(${removed.username})：角色 ${moved.role || 0}、成员 ${moved.member || 0}、模板 ${moved.task_template || 0}、实例 ${moved.task_instance || 0}（已自动备份）`,
        );
      }
      setDeleteTarget(null);
      setDeleteConfirmInput('');
      setDeleteTransferTo(null);
      setDeleteMode('transfer');
      await loadAccounts();
    } catch (err) {
      toast.error(err instanceof Error ? plainError(err.message) : '删除失败');
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* 顶部标题与操作栏 */}
      <div className="bg-white rounded-2xl border border-slate-200/90 shadow-2xs p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-lg font-bold text-slate-900 tracking-tight">分级管理员账号与权限</h2>
            <span className="text-xs text-slate-400 tabular-nums">
              · 共 {accounts.length} 个管理员账号
            </span>
          </div>
          <p className="text-xs text-slate-500 mt-1">
            超级管理员 <code className="font-mono font-semibold text-slate-700">admin</code>{' '}
            可查看全平台全部数据。分级管理员使用独立工作台，首次登录须修改初始密码。
          </p>
        </div>

        <button
          type="button"
          onClick={() => {
            setNewUsername('');
            setNewDisplayName('');
            setNewPlatforms(['zdxlz']);
            setCreateOpen(true);
          }}
          className="px-4 py-2.5 bg-blue-600 hover:bg-blue-700 text-white font-semibold text-xs rounded-xl shadow-xs flex items-center gap-1.5 cursor-pointer shrink-0 transition-colors"
        >
          <UserPlus className="w-4 h-4" />
          <span>开设分级管理员</span>
        </button>
      </div>

      {/* 管理员列表 */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {loading ? (
          <div className="col-span-2 bg-white rounded-2xl border border-slate-200/90 p-12 text-center text-xs text-slate-400">
            正在加载管理员账号列表…
          </div>
        ) : (
          accounts.map((acc) => {
            const isSuper = acc.role_level === 'super_admin';
            const platforms =
              Array.isArray(acc.allowed_platforms) && acc.allowed_platforms.length > 0
                ? acc.allowed_platforms
                : (['zdxlz'] as OfficePlatform[]);

            return (
              <div
                key={acc.id}
                className={`bg-white rounded-2xl border p-5 flex flex-col justify-between gap-4 transition-all ${
                  isSuper ? 'border-blue-200/90' : 'border-slate-200/90'
                }`}
              >
                <div className="space-y-3.5">
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-3 min-w-0">
                      <div
                        className={`w-10 h-10 rounded-xl font-bold text-sm flex items-center justify-center shrink-0 text-white ${
                          isSuper ? 'bg-blue-600' : acc.enabled ? 'bg-indigo-600' : 'bg-slate-400'
                        }`}
                      >
                        {(acc.display_name || acc.username).slice(0, 1).toUpperCase()}
                      </div>
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="font-bold text-slate-900 text-sm truncate">
                            {acc.display_name}
                          </span>
                          <span className="font-mono text-xs text-slate-500">
                            @{acc.username}
                          </span>
                        </div>
                        <div className="text-[11px] text-slate-500 flex items-center gap-1.5 mt-0.5 flex-wrap">
                          <span
                            className={
                              isSuper
                                ? 'text-blue-600 font-semibold'
                                : 'text-indigo-600 font-medium'
                            }
                          >
                            {isSuper ? '超级管理员（全局可见）' : '分级管理员（独立工作空间）'}
                          </span>
                          <span aria-hidden="true">·</span>
                          <span>
                            {acc.must_change_password
                              ? '待首次登录修改初始密码'
                              : '已设置正式密码'}
                          </span>
                        </div>
                      </div>
                    </div>

                    <div className="text-xs font-medium shrink-0">
                      {acc.enabled ? (
                        <span className="text-emerald-700 inline-flex items-center gap-1">
                          <CheckCircle2 className="w-3.5 h-3.5" />
                          <span>正常启用</span>
                        </span>
                      ) : (
                        <span className="text-slate-400 inline-flex items-center gap-1">
                          <Ban className="w-3.5 h-3.5" />
                          <span>已停用</span>
                        </span>
                      )}
                    </div>
                  </div>

                  {/* 开通的办公软件权限展示行 */}
                  <div className="px-3.5 py-2.5 rounded-xl bg-slate-50/90 border border-slate-100 flex items-center justify-between gap-2 text-xs">
                    <span className="text-slate-500 font-medium">已开通办公软件权限：</span>
                    <div className="flex items-center gap-2 flex-wrap">
                      {(['zdxlz', 'wecom'] as OfficePlatform[]).map((p) => {
                        const allowed = isSuper || platforms.includes(p);
                        return (
                          <span
                            key={p}
                            className={`inline-flex items-center gap-1 font-semibold ${
                              allowed ? 'text-blue-700' : 'text-slate-300 line-through'
                            }`}
                          >
                            {allowed ? (
                              <Check className="w-3.5 h-3.5 text-blue-600" />
                            ) : (
                              <Lock className="w-3 h-3 text-slate-300" />
                            )}
                            <span>{PLATFORM_LABELS[p]}</span>
                          </span>
                        );
                      })}
                    </div>
                  </div>

                  {/* 独立工作空间统计（2026-11-06 平台口径：角色/成员/模板按当前办公软件过滤；实例固定只看今天，与实例面板对齐） */}
                  <div className="grid grid-cols-4 gap-2 pt-0.5">
                    <div className="bg-slate-50/80 border border-slate-100 rounded-xl p-2.5">
                      <div className="text-[11px] text-slate-400 flex items-center gap-1">
                        <Users className="w-3 h-3" />
                        <span>角色分组</span>
                      </div>
                      <div className="text-sm font-bold text-slate-800 font-mono tabular-nums mt-0.5">
                        {acc.role_count}
                      </div>
                      <div
                        className="text-[10px] text-slate-400 mt-0.5 truncate cursor-help"
                        title={`各平台角色分布（含未选中的平台）：${formatRolePlatforms(acc.role_platforms) || '—'}`}
                      >
                        当前平台
                      </div>
                    </div>
                    <div className="bg-slate-50/80 border border-slate-100 rounded-xl p-2.5">
                      <div className="text-[11px] text-slate-400 flex items-center gap-1">
                        <Shield className="w-3 h-3" />
                        <span>在册成员</span>
                      </div>
                      <div className="text-sm font-bold text-slate-800 font-mono tabular-nums mt-0.5">
                        {acc.member_count}
                      </div>
                      <div className="text-[10px] text-slate-400 mt-0.5">按人去重</div>
                    </div>
                    <div className="bg-slate-50/80 border border-slate-100 rounded-xl p-2.5">
                      <div className="text-[11px] text-slate-400 flex items-center gap-1">
                        <FileSpreadsheet className="w-3 h-3" />
                        <span>任务模板</span>
                      </div>
                      <div className="text-sm font-bold text-slate-800 font-mono tabular-nums mt-0.5">
                        {acc.template_count}
                      </div>
                    </div>
                    <div className="bg-slate-50/80 border border-slate-100 rounded-xl p-2.5">
                      <div className="text-[11px] text-slate-400 flex items-center gap-1">
                        <ClipboardCheck className="w-3 h-3" />
                        <span>任务实例</span>
                      </div>
                      <div className="text-sm font-bold text-slate-800 font-mono tabular-nums mt-0.5">
                        {acc.instance_count_today ?? 0}
                      </div>
                      <div className="text-[10px] text-slate-400 mt-0.5">今日</div>
                    </div>
                  </div>
                </div>

                {/* 底部操作区 */}
                <div className="pt-3 border-t border-slate-100 flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="text-[11px] text-slate-400 font-mono tabular-nums">
                    创建于 {acc.created_at.slice(0, 16)}
                  </span>

                  {isSuper ? (
                    <span className="text-[11px] text-slate-400 inline-flex items-center gap-1">
                      <Lock className="w-3 h-3" />
                      <span>超管主账号拥有全部办公软件与全局查看权限</span>
                    </span>
                  ) : (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => openEditModal(acc)}
                        className="px-2.5 py-1.5 rounded-lg bg-blue-50 hover:bg-blue-100 text-blue-700 font-semibold inline-flex items-center gap-1 cursor-pointer transition-colors"
                      >
                        <Settings2 className="w-3.5 h-3.5" />
                        <span>分配办公软件权限</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => setResetTarget(acc)}
                        className="px-2.5 py-1.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-semibold inline-flex items-center gap-1 cursor-pointer transition-colors"
                        title="生成新的初始密码并要求下次登录改密"
                      >
                        <Key className="w-3.5 h-3.5 text-slate-500" />
                        <span>重置初始密码</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => void handleToggleEnabled(acc)}
                        title={acc.enabled
                          ? '停用后：立即踢下线并禁止登录；名下全部模板停止派发（不建实例/不发提醒），数据全保留，重新启用即恢复'
                          : '重新启用：名下模板恢复调度（可逆操作）'}
                        className="px-2.5 py-1.5 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 font-semibold inline-flex items-center gap-1 cursor-pointer transition-colors"
                      >
                        {acc.enabled ? (
                          <>
                            <Ban className="w-3.5 h-3.5 text-amber-600" />
                            <span>停用</span>
                          </>
                        ) : (
                          <>
                            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
                            <span>启用</span>
                          </>
                        )}
                      </button>

                      <button
                        type="button"
                        title="删除该分级管理员：账号与名下全部数据（可选先移交数据）"
                        onClick={() => {
                          setDeleteMode('transfer');
                          setDeleteConfirmInput('');
                          setDeleteTransferTo(
                            accounts.find((a) => a.id !== acc.id && a.role_level === 'sub_admin')?.id ?? null,
                          );
                          setDeleteTarget(acc);
                        }}
                        className="px-2.5 py-1.5 rounded-lg bg-slate-100 hover:bg-rose-50 text-slate-600 hover:text-rose-600 font-semibold inline-flex items-center gap-1 cursor-pointer transition-colors"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                        <span>删除</span>
                      </button>
                    </div>
                  )}
                </div>
              </div>
            );
          })
        )}
      </div>

      {/* 开设分级管理员弹窗 */}
      {createOpen && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl max-w-md w-full p-6 shadow-2xl border border-slate-200 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <div>
                <h3 className="font-bold text-slate-900 text-base">开设分级管理员账号</h3>
                <p className="text-[11px] text-slate-400">
                  新账号拥有独立干净的工作空间，可按需开通单个或多个办公软件权限
                </p>
              </div>
              <button
                onClick={() => setCreateOpen(false)}
                className="p-1 rounded-lg hover:bg-slate-100 text-slate-400 cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <form onSubmit={handleCreateSubAdmin} className="space-y-3.5 text-xs">
              <div>
                <label className="font-semibold text-slate-700 block mb-1">
                  分级管理员登录账号名 <span className="text-rose-500">*</span>
                </label>
                <input
                  type="text"
                  autoFocus
                  value={newUsername}
                  onChange={(e) => setNewUsername(e.target.value)}
                  placeholder="以用户名称命名，例如：zhangsan 或 chengxi_admin"
                  className="w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-slate-800 outline-none focus:bg-white focus:border-blue-500 font-mono"
                />
              </div>

              <div>
                <label className="font-semibold text-slate-700 block mb-1">
                  管理员姓名 <span className="text-rose-500">*</span>
                </label>
                <input
                  type="text"
                  value={newDisplayName}
                  onChange={(e) => setNewDisplayName(e.target.value)}
                  placeholder="请填写公司通讯录中的姓名"
                  className="w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-slate-800 outline-none focus:bg-white focus:border-blue-500"
                />
              </div>

              <label className="block font-semibold text-slate-700">
                管理员联系手机号 <span className="text-rose-500">*</span>
                <input
                  type="tel"
                  autoComplete="tel"
                  inputMode="tel"
                  maxLength={11}
                  value={newPhone}
                  onChange={(e) => setNewPhone(e.target.value)}
                  className="mt-1 w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-slate-800 outline-none focus:bg-white focus:border-blue-500"
                />
              </label>

              <div>
                <label className="font-semibold text-slate-700 block mb-1.5">
                  分配开通办公软件权限（可单选或多选） <span className="text-rose-500">*</span>
                </label>
                <div className="grid grid-cols-2 gap-2.5">
                  {(['zdxlz', 'wecom'] as OfficePlatform[]).map((p) => {
                    const checked = newPlatforms.includes(p);
                    return (
                      <label
                        key={p}
                        className={`flex items-center gap-2.5 p-3 rounded-xl border cursor-pointer transition-all ${
                          checked
                            ? 'bg-blue-50/70 border-blue-500 text-blue-900 font-semibold'
                            : 'bg-slate-50 border-slate-200 text-slate-600 hover:bg-white'
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleNewPlatform(p)}
                          className="w-3.5 h-3.5 accent-blue-600"
                        />
                        <span>{PLATFORM_LABELS[p]}</span>
                      </label>
                    );
                  })}
                </div>
              </div>

              <p className="text-slate-600">创建后会生成随机初始密码，首次登录时须修改。</p>

              <div className="pt-2 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setCreateOpen(false)}
                  className="px-4 py-2 rounded-xl text-slate-600 hover:bg-slate-100 font-medium cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={creating}
                  className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-xl font-semibold cursor-pointer disabled:opacity-60"
                >
                  {creating ? '正在创建…' : '确认开设账号'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 分配办公软件权限与显示名称弹窗 */}
      {editTarget && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl max-w-md w-full p-6 shadow-2xl border border-slate-200 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <div>
                <h3 className="font-bold text-slate-900 text-base">
                  分配办公软件权限 · @{editTarget.username}
                </h3>
                <p className="text-[11px] text-slate-400">
                  勾选该分级管理员可使用的办公软件（单个或多个）
                </p>
              </div>
              <button
                onClick={() => setEditTarget(null)}
                className="p-1 rounded-lg hover:bg-slate-100 text-slate-400 cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <form onSubmit={handleSaveEdit} className="space-y-3.5 text-xs">
              <div>
                <label className="font-semibold text-slate-700 block mb-1">显示名称 / 备注</label>
                <input
                  type="text"
                  value={editDisplayName}
                  onChange={(e) => setEditDisplayName(e.target.value)}
                  className="w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-slate-800 outline-none focus:bg-white focus:border-blue-500"
                />
              </div>

              <label className="block font-semibold text-slate-700">
                管理员联系手机号（选填）
                <input
                  type="tel"
                  autoComplete="tel"
                  value={editPhone}
                  onChange={(e) => setEditPhone(e.target.value)}
                  className="mt-1 w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-slate-800 outline-none focus:bg-white focus:border-blue-500"
                />
              </label>

              <div>
                <label className="font-semibold text-slate-700 block mb-1.5">
                  开通办公软件权限（可单选或多选） <span className="text-rose-500">*</span>
                </label>
                <div className="grid grid-cols-2 gap-2.5">
                  {(['zdxlz', 'wecom'] as OfficePlatform[]).map((p) => {
                    const checked = editPlatforms.includes(p);
                    return (
                      <label
                        key={p}
                        className={`flex items-center gap-2.5 p-3 rounded-xl border cursor-pointer transition-all ${
                          checked
                            ? 'bg-blue-50/70 border-blue-500 text-blue-900 font-semibold'
                            : 'bg-slate-50 border-slate-200 text-slate-600 hover:bg-white'
                        }`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleEditPlatform(p)}
                          className="w-3.5 h-3.5 accent-blue-600"
                        />
                        <span>{PLATFORM_LABELS[p]}</span>
                      </label>
                    );
                  })}
                </div>
              </div>

              <div className="pt-2 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setEditTarget(null)}
                  className="px-4 py-2 rounded-xl text-slate-600 hover:bg-slate-100 font-medium cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="submit"
                  disabled={savingEdit}
                  className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-xl font-semibold cursor-pointer disabled:opacity-60"
                >
                  {savingEdit ? '正在保存…' : '保存权限配置'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 重置初始密码确认弹窗 */}
      {issuedPassword && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <section role="dialog" aria-modal="true" aria-labelledby="issued-password-title"
            className="w-full max-w-md space-y-4 rounded-2xl bg-white p-6 shadow-xl">
            <h3 id="issued-password-title" className="font-bold text-slate-900">初始密码 · {issuedPassword.username}</h3>
            <p className="text-sm text-slate-600">初始密码仅显示一次，请妥善保存。</p>
            <code className="block select-all break-all rounded-lg bg-slate-100 p-3">{issuedPassword.password}</code>
            <div className="flex justify-end gap-2 text-sm">
              <button type="button" className="rounded-lg px-4 py-2 text-blue-700 hover:bg-blue-50"
                onClick={async () => {
                  if (await copyText(issuedPassword.password)) toast.success('已复制初始密码');
                  else toast.warning('自动复制失败，请选中密码手动复制');
                }}>
                一键复制
              </button>
              <button type="button" className="rounded-lg bg-blue-600 px-4 py-2 text-white"
                onClick={() => setIssuedPassword(null)}>
                完成
              </button>
            </div>
          </section>
        </div>
      )}

      {resetTarget && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl max-w-md w-full p-6 shadow-2xl border border-slate-200 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <div>
                <h3 className="font-bold text-slate-900 text-base">确认重置为默认初始密码？</h3>
                <p className="text-[11px] text-slate-400">
                  目标账号：{resetTarget.display_name} (@{resetTarget.username})
                </p>
              </div>
              <button
                onClick={() => setResetTarget(null)}
                className="p-1 rounded-lg hover:bg-slate-100 text-slate-400 cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="text-xs text-slate-600 space-y-2 leading-relaxed">
              <p>
                重置后会生成新的随机初始密码并撤销该账号的在线会话。下次登录须修改密码。
              </p>
            </div>

            <div className="pt-2 flex justify-end gap-2 text-xs">
              <button
                type="button"
                onClick={() => setResetTarget(null)}
                className="px-4 py-2 rounded-xl text-slate-600 hover:bg-slate-100 font-medium cursor-pointer"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => void handleConfirmResetPassword()}
                disabled={resetting}
                className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-xl font-semibold cursor-pointer disabled:opacity-60"
              >
                {resetting ? '正在重置…' : '确认重置'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 删除分级管理员弹窗（2026-11-05 级联语义：可选先移交；输入账号名确认；执行前自动备份） */}
      {deleteTarget && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl max-w-lg w-full p-6 shadow-2xl border border-slate-200 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-100 pb-3">
              <h3 className="font-bold text-slate-900 text-base">删除分级管理员「{deleteTarget.display_name}」(@{deleteTarget.username})？</h3>
              <button
                onClick={() => setDeleteTarget(null)}
                className="p-1 rounded-lg hover:bg-slate-100 text-slate-400 cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="space-y-2">
              <label className="flex items-start gap-2 p-2.5 rounded-xl border border-slate-200 cursor-pointer hover:bg-slate-50 transition-colors">
                <input
                  type="radio"
                  checked={deleteMode === 'transfer'}
                  onChange={() => setDeleteMode('transfer')}
                  className="mt-0.5 accent-blue-600"
                />
                <span className="text-xs">
                  <strong className="text-slate-800">先移交数据，再删除空账号（推荐）</strong>
                  <span className="block text-slate-500 mt-0.5">
                    名下角色/成员/模板/实例整体移交给接替管理员，业务不中断；然后删除账号本身。
                  </span>
                </span>
              </label>
              {deleteMode === 'transfer' && (
                <div className="pl-7 pr-2">
                  <select
                    value={deleteTransferTo ?? ''}
                    onChange={(e) => setDeleteTransferTo(Number(e.target.value) || null)}
                    className="w-full bg-slate-50 border border-slate-200 rounded-xl p-2 text-xs text-slate-800 outline-none focus:bg-white focus:border-blue-500"
                  >
                    <option value="">选择接替的管理员…</option>
                    {accounts
                      .filter((a) => a.id !== deleteTarget.id && a.role_level === 'sub_admin')
                      .map((a) => (
                        <option key={a.id} value={a.id}>
                          {a.display_name || a.username} (@{a.username})
                        </option>
                      ))}
                  </select>
                  {accounts.filter((a) => a.id !== deleteTarget.id && a.role_level === 'sub_admin').length === 0 && (
                    <div className="text-[11px] text-amber-600 mt-1">
                      没有其他分级管理员可接替，请改用「直接级联删除」。
                    </div>
                  )}
                </div>
              )}
              <label className="flex items-start gap-2 p-2.5 rounded-xl border border-slate-200 cursor-pointer hover:bg-slate-50 transition-colors">
                <input
                  type="radio"
                  checked={deleteMode === 'purge'}
                  onChange={() => setDeleteMode('purge')}
                  className="mt-0.5 accent-rose-600"
                />
                <span className="text-xs">
                  <strong className="text-rose-700">直接级联删除（不可恢复）</strong>
                  <span className="block text-slate-500 mt-0.5">
                    账号与名下全部数据一并物理删除：角色 {deleteTarget.role_count || 0}、成员 {deleteTarget.member_count || 0}（去重）、模板 {deleteTarget.template_count || 0}、实例 {deleteTarget.instance_count || 0}，含提交记录与附件；
                    仅当某手机号在全平台再无任何名册归属时，其激活绑定才被一并清除。
                    执行前系统会自动做一次数据库备份（唯一恢复途径）。
                  </span>
                </span>
              </label>
            </div>

            <div>
              <label className="text-xs font-semibold text-slate-700 block mb-1">
                请输入该管理员账号名 <span className="font-mono text-rose-600">@{deleteTarget.username}</span> 以确认：
              </label>
              <input
                type="text"
                value={deleteConfirmInput}
                onChange={(e) => setDeleteConfirmInput(e.target.value)}
                placeholder={deleteTarget.username}
                className="w-full bg-slate-50 border border-slate-200 rounded-xl p-2.5 text-xs text-slate-800 outline-none focus:bg-white focus:border-rose-500 font-mono"
              />
            </div>

            <div className="pt-2 flex justify-end gap-2 text-xs">
              <button
                type="button"
                onClick={() => setDeleteTarget(null)}
                className="px-4 py-2 rounded-xl text-slate-600 hover:bg-slate-100 font-medium cursor-pointer"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => void handleDeleteSubAdmin()}
                disabled={
                  deleting ||
                  deleteConfirmInput.trim() !== deleteTarget.username ||
                  (deleteMode === 'transfer' &&
                    accounts.filter((a) => a.id !== deleteTarget.id && a.role_level === 'sub_admin').length === 0)
                }
                className="px-4 py-2 bg-rose-600 hover:bg-rose-700 text-white rounded-xl font-semibold cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {deleting
                  ? '正在删除…'
                  : deleteMode === 'transfer'
                    ? '移交数据并删除账号'
                    : '确认级联删除'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
