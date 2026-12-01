import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { api } from './api';
import {
  AdminAccountItem,
  AdminHealth,
  AdminRoleLevel,
  InstanceStats,
  OfficePlatform,
  RoleItem,
} from './types';

export type Platform = OfficePlatform;
const PLATFORM_KEY = 'imtask.platform';

export interface CurrentAdminInfo {
  id?: number;
  username: string;
  display_name?: string;
  role_level?: AdminRoleLevel;
  allowed_platforms?: OfficePlatform[];
  must_change_password: boolean;
}

interface AppContextType {
  me: CurrentAdminInfo;
  isSuperAdmin: boolean;
  allowedPlatforms: Platform[];
  ownerFilter: string;
  setOwnerFilter: (ownerId: string) => void;
  adminAccounts: AdminAccountItem[];
  templateCounts: TemplateCounts;
  roles: RoleItem[];
  stats: InstanceStats | null;
  health: AdminHealth | null;
  loading: boolean;
  platform: Platform;
  setPlatform: (p: Platform) => void;
  memberDistinctTotal: number;
  /* 2026-11-16 任务数据统计：模板行「统计」按钮 → 联动选中任务（seq 自增支持重复点击重置） */
  statsFocus: { id: string; seq: number };
  setStatsFocus: (templateId: string) => void;
  /* 2026-11-23 授权成员发布任务：空状态「前往成员名册配置授权」→ 切到角色名册页（seq 自增支持重复点击） */
  tabFocus: { tab: string; seq: number };
  setTabFocus: (tab: string) => void;
  refreshAll: () => Promise<void>;
  refreshTemplateCounts: () => Promise<void>;
  refreshRoles: () => Promise<void>;
  refreshStats: () => Promise<void>;
  refreshAdminAccounts: () => Promise<void>;
}

const AppContext = createContext<AppContextType | null>(null);
type TemplateCounts = { total: number; enabled_total: number };

export const AppProvider: React.FC<{ me: CurrentAdminInfo; children: React.ReactNode }> = ({
  me,
  children,
}) => {
  const isSuperAdmin = me.role_level === 'super_admin' || me.username === 'admin';
  const allowedPlatforms: Platform[] =
    isSuperAdmin
      ? ['zdxlz', 'wecom']
      : Array.isArray(me.allowed_platforms) && me.allowed_platforms.length > 0
        ? me.allowed_platforms
        : ['zdxlz'];

  const [templateCounts, setTemplateCounts] = useState<TemplateCounts>({ total: 0, enabled_total: 0 });
  const [roles, setRoles] = useState<RoleItem[]>([]);
  const [memberDistinctTotal, setMemberDistinctTotal] = useState(0);
  const [stats, setStats] = useState<InstanceStats | null>(null);
  const [health, setHealth] = useState<AdminHealth | null>(null);
  const [adminAccounts, setAdminAccounts] = useState<AdminAccountItem[]>([]);
  const [loading, setLoading] = useState(true);
  // 超管默认看全部管理员 ('all')，也可切换看某个具体管理员 ('1', '2', ...)
  const [ownerFilter, setOwnerFilterState] = useState<string>('all');
  /* 2026-11-16 任务数据统计：跨面板联动（模板列表「统计」→ 切到统计页并选中该任务） */
  const [statsFocus, setStatsFocusState] = useState<{ id: string; seq: number }>({ id: '', seq: 0 });
  const setStatsFocus = useCallback((templateId: string) => {
    setStatsFocusState((s) => ({ id: String(templateId || ''), seq: s.seq + 1 }));
  }, []);
  /* 2026-11-23：跨页签跳转（空状态 CTA → 角色与成员名册） */
  const [tabFocus, setTabFocusState] = useState<{ tab: string; seq: number }>({ tab: '', seq: 0 });
  const setTabFocus = useCallback((tab: string) => {
    setTabFocusState((s) => ({ tab: String(tab || ''), seq: s.seq + 1 }));
  }, []);
  // 平台/管理员切换会立刻触发新一轮 refreshAll，上一轮的响应可能更慢才回来；
  // 用自增序号只认最后一轮，避免旧平台的数据覆盖当前平台的列表。
  const refreshSeq = useRef(0);

  const [platform, setPlatformState] = useState<Platform>(() => {
    const saved = (localStorage.getItem(PLATFORM_KEY) || '').trim() as Platform;
    const candidate: Platform = saved === 'zdxlz' || saved === 'wecom' ? saved : 'zdxlz';
    return allowedPlatforms.includes(candidate) ? candidate : allowedPlatforms[0] || 'zdxlz';
  });

  // 当切换登录账号或权限变更时，若当前 platform 不在 allowedPlatforms 内，自动切到首个允许的平台
  useEffect(() => {
    if (!allowedPlatforms.includes(platform)) {
      const fallback = allowedPlatforms[0] || 'zdxlz';
      setPlatformState(fallback);
      localStorage.setItem(PLATFORM_KEY, fallback);
    }
  }, [allowedPlatforms, platform]);

  const setPlatform = useCallback(
    (p: Platform) => {
      if (!allowedPlatforms.includes(p)) return;
      setPlatformState(p);
      localStorage.setItem(PLATFORM_KEY, p);
    },
    [allowedPlatforms],
  );

  const setOwnerFilter = useCallback((ownerId: string) => {
    setOwnerFilterState(ownerId || 'all');
  }, []);

  // 首次进入（没有本地记忆）时，跟随后端「当前启用通道」（受 allowedPlatforms 约束）。
  useEffect(() => {
    if (localStorage.getItem(PLATFORM_KEY)) return;
    void (async () => {
      try {
        const res = await api.get<{ active_channel?: string }>('/api/admin/channel-config');
        if (!localStorage.getItem(PLATFORM_KEY)) {
          const preferred: Platform =
            res?.active_channel === 'wecom' || res?.active_channel === 'wecom_aibot'
              ? 'wecom'
              : 'zdxlz';
          if (allowedPlatforms.includes(preferred)) {
            setPlatformState(preferred);
          }
        }
      } catch {
        /* 读不到就保持默认 */
      }
    })();
  }, [allowedPlatforms]);

  const ownerQuery = isSuperAdmin && ownerFilter ? `&owner_id=${encodeURIComponent(ownerFilter)}` : '';

  const templateCountUrl = `/api/admin/templates?size=1&names_only=1&platform=${platform}${ownerQuery}`;
  const refreshTemplateCounts = useCallback(async () => {
    const seq = refreshSeq.current;
    const res = await api.get<TemplateCounts>(templateCountUrl);
    if (seq === refreshSeq.current) setTemplateCounts(res);
  }, [templateCountUrl]);

  const refreshRoles = useCallback(async () => {
    const res = await api.get<{ ok: boolean; items: RoleItem[]; member_distinct_total?: number }>(
      `/api/admin/roles?platform=${platform}${ownerQuery}`,
    );
    setRoles(res.items || []);
    /* 2026-11-05：在册人数改用后端按人去重口径（一人多角色只算一次） */
    setMemberDistinctTotal(Number(res.member_distinct_total || 0));
  }, [platform, ownerQuery]);

  const refreshStats = useCallback(async () => {
    const res = await api.get<InstanceStats>(
      `/api/admin/instances/stats?platform=${platform}${ownerQuery}`,
    );
    setStats(res);
  }, [platform, ownerQuery]);

  const refreshAdminAccounts = useCallback(async () => {
    if (!isSuperAdmin) return;
    try {
      /* 2026-11-06 平台口径：账号卡片统计（角色/成员/模板/今日实例）按当前办公软件过滤 */
      const res = await api.get<{ ok: boolean; items: AdminAccountItem[] }>(
        `/api/admin/accounts?platform=${platform}`,
      );
      setAdminAccounts(res.items || []);
    } catch (e) {
      console.warn('刷新管理员账号列表失败', e);
    }
  }, [isSuperAdmin, platform]);

  const refreshAll = useCallback(async () => {
    const seq = ++refreshSeq.current;
    try {
      const [tplRes, roleRes, statRes, healthRes] = await Promise.all([
        api.get<TemplateCounts>(templateCountUrl),
        api.get<{ ok: boolean; items: RoleItem[]; member_distinct_total?: number }>(
          `/api/admin/roles?platform=${platform}${ownerQuery}`,
        ),
        api.get<InstanceStats>(`/api/admin/instances/stats?platform=${platform}${ownerQuery}`),
        api.get<AdminHealth>('/api/admin/health'),
      ]);
      if (seq !== refreshSeq.current) return;
      setTemplateCounts(tplRes);
      setRoles(roleRes.items || []);
      setMemberDistinctTotal(Number(roleRes.member_distinct_total || 0));
      setStats(statRes);
      setHealth(healthRes);
      if (isSuperAdmin) {
        await refreshAdminAccounts();
      }
    } catch (e) {
      console.warn('刷新后台数据失败', e);
    } finally {
      if (seq === refreshSeq.current) setLoading(false);
    }
  }, [platform, ownerQuery, isSuperAdmin, refreshAdminAccounts, templateCountUrl]);

  useEffect(() => {
    void refreshAll();
  }, [refreshAll]);

  return (
    <AppContext.Provider
      value={{
        me,
        isSuperAdmin,
        allowedPlatforms,
        ownerFilter,
        setOwnerFilter,
        adminAccounts,
        templateCounts,
        roles,
        stats,
        health,
        loading,
        platform,
        setPlatform,
        memberDistinctTotal,
        statsFocus,
        setStatsFocus,
        tabFocus,
        setTabFocus,
        refreshAll,
        refreshTemplateCounts,
        refreshRoles,
        refreshStats,
        refreshAdminAccounts,
      }}
    >
      {children}
    </AppContext.Provider>
  );
};

export const useAppStore = () => {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useAppStore must be used within AppProvider');
  return ctx;
};
