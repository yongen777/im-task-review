export type TemplateKind = 'notice' | 'upload' | 'form' | 'image' | 'file';
export type TemplatePeriod = 'day' | 'week' | 'month';
export type OfficePlatform = 'zdxlz' | 'wecom';
export type AdminRoleLevel = 'super_admin' | 'sub_admin';

export interface AdminAccountItem {
  id: number;
  username: string;
  display_name: string;
  phone?: string;
  role_level: AdminRoleLevel;
  enabled: boolean;
  must_change_password: boolean;
  allowed_platforms: OfficePlatform[];
  role_count: number;
  member_count: number;
  template_count: number;
  instance_count: number;
  /* 2026-11-06 口径注解：角色分组按平台隔离（同名角色密信/企微各一行），
     总数与角色面板（按当前平台过滤）对不上时看这个分布；今日实例对应实例面板的默认过滤（今天）。 */
  role_platforms?: Record<string, number>;
  instance_count_today?: number;
  last_login_at: string | null;
  created_at: string;
}

export interface GlobalActivatedMemberItem {
  phone: string;
  in_role?: boolean;
  name: string;
  dept: string;
  activations: { zdxlz: boolean; wecom: boolean };
  usable: boolean;
  status?: 'active' | 'disabled';
  external_id?: string | null;
  activated_at?: string | null;
  source_owner_display_name?: string | null;
}

export interface FormFieldSpec {
  key: string;
  label: string;
  type: 'text' | 'number' | 'select' | 'boolean';
  required: boolean;
  unit?: string;
  options?: string[];
}

export type NoticeContentFormat = 'text' | 'image' | 'file' | 'video';
export type NoticeReceiptMode = 'link' | 'text';

export interface VariableNoticeConfig {
  platform: string;
  rows: { row: number; cells: Record<string, string> }[];
}

export interface VariableNoticeIssue {
  row: number;
  phone: string;
  reason: string;
}

export interface NoticeMessageItem {
  id: string;
  format: NoticeContentFormat;
  asset_id?: string;
  text_content?: string;
  file_name?: string;
  file_url?: string;
  file_mime?: string;
  file_size?: number;
  file_caption?: string;
  /** 已上传到服务端的图片相对路径（notice_attach/xxx.png），到点直接推送这张图 */
  image_path?: string;
}

// 统一上传任务的 H5 组件模块类型：字段（报数类型）、文本、图片、文件
export type UploadH5Module = 'fields' | 'text' | 'image' | 'file';

export interface DataInboxRecord {
  source_key: string;
  created_at: string;
  status: 'waiting' | 'processing' | 'queued' | 'sending' | 'media_waiting' | 'media_staged'
    | 'media_pending' | 'media_sending' | 'success' | 'failed' | 'skipped';
  row_count: number | null;
  error_msg: string | null;
  wait_until?: string | null;
}

export interface DataInboxMedia {
  batch_id: string;
  source_key: string;
  stored_at: string;
  media_count: number;
  media_types: Partial<Record<'image' | 'file' | 'video', number>>;
  items: { name: string; kind: 'image' | 'file' | 'video'; size: number; caption_summary: string; preview_url: string }[];
}

export interface TemplateSpec {
  // 纯通知提醒配置
  notice_items?: NoticeMessageItem[];
  notice_receipt?: { enabled: boolean; mode?: NoticeReceiptMode; phrase?: string; button_label?: string; receipt_guide_text?: string };
  variable_notice?: { platform: string; count: number };
  data_source_key?: string;
  max_file_age_hours?: number;
  media_wait_minutes?: number;
  auto_push_on_stage?: boolean;
  min_rows?: number;
  // 统一上传任务配置（下发提醒文本 + 专属 H5 链接 + 上传完成反馈）
  upload_modules?: UploadH5Module[]; // 选择 H5 链接包含的上传项：字段(报数)、文本、图片、文件
  fields?: FormFieldSpec[]; // 报数字段配置
  text_label?: string; // 文本反馈标题
  text_placeholder?: string; // 文本反馈占位提示
  image_max_count?: number; // 图片上传最大张数
  allow_multiple_images?: boolean;
  allow_multiple_files?: boolean;
  file_allow_ext?: string[]; // 允许的文件后缀
  max_count?: number;
  max_size_mb?: number;
  allow_ext?: string[];
  feedback_message?: string; // 上传完成后的反馈结束语
  require_review?: boolean; // 仅上传任务可选 true(需审核) | false(无需审核)
}

export interface TemplateItem {
  id: number;
  name: string;
  kind: TemplateKind;
  period: TemplatePeriod;
  role_id: string;
  /** 支持关联多个业务角色（向后兼容单角色 role_id） */
  role_ids?: string[];
  remind_at: string;
  notice_times?: string[] | null;
  deadline: string | null;
  /* 2026-11-12 任务E1：截止配置三件套（has_deadline=false = 无截止，展示「不限」） */
  has_deadline?: boolean;
  deadline_type?: 'same_day' | 'weekend' | 'month_end' | null;
  deadline_time?: string | null;
  /* 2026-11-12 晚 · 不定期任务（菜单自选）：无推送时刻/无截止，调度物理隔离——
     成员私聊回复【菜单】自主获取一次性填报链接（Pull 模式） */
  is_adhoc?: boolean;
  is_manual?: boolean;
  manual_deadline_at?: string | null;
  text_tpl: string;
  spec: TemplateSpec;
  enabled: boolean;
  /* 2026-10-29 P1-5：模板列表回显需要这两个字段，否则快捷启停/编辑会把配置写丢 */
  need_review?: boolean;
  attach_image_path?: string | null;
  /* 2026-10-29 H5 图文页：管理员填写的图片名称（描述），直链文案与 H5 页面标题用 */
  attach_image_name?: string | null;
  /* 2026-10-29 执行日：day 周期模板只在选中的周几执行；null/空 = 每天（周一=1…周日=7） */
  exec_weekdays?: number[] | null;
  anchor_weekday?: number | null;
  anchor_dom?: number | null;
  /* 2026-11-10 月度执行日：每月几号执行（1~31 多选）；null/空 = 未启用月度（回落每周判定）。
     选中 31 = 当月最后一天也执行（自动适配 2 月 28/29、小月 30） */
  exec_dom_days?: number[] | null;
  owner_id?: number;
  owner_username?: string;
  owner_display_name?: string | null;
  platform?: OfficePlatform;
  created_at: string;
  updated_at?: string;
}

export function getTemplateRoleIds(
  tpl: { role_id?: string; role_ids?: string[] } | null | undefined,
): string[] {
  if (!tpl) return [];
  if (Array.isArray(tpl.role_ids) && tpl.role_ids.length > 0) {
    return Array.from(new Set(tpl.role_ids.map((r) => String(r).trim()).filter(Boolean)));
  }
  if (typeof tpl.role_id === 'string' && tpl.role_id.trim()) {
    return Array.from(
      new Set(
        tpl.role_id
          .split(',')
          .map((r) => r.trim())
          .filter(Boolean),
      ),
    );
  }
  return [];
}

export interface RoleItem {
  role_id: string;
  role_name: string;
  description: string;
  member_count: number;
  active_count: number;
  activated_count: number;
  owner_id?: number;
  owner_username?: string;
  owner_display_name?: string | null;
  platform?: OfficePlatform;
  enabled?: boolean;
  created_at?: string;
}

export interface RoleMemberItem {
  phone: string;
  name: string;
  dept: string;
  status: 'active' | 'disabled';
  activation: 'activated' | 'pending';
  is_left_org?: boolean;
  activations?: { zdxlz: boolean; wecom: boolean };
  usable?: boolean;
  external_id?: string | null;
  activated_at?: string | null;
  owner_id?: number;
  owner_username?: string;
  owner_display_name?: string | null;
  created_at?: string;
}

export interface UnactivatedMemberItem {
  phone: string;
  name: string;
  /* 2026-11-03：H5 登记表单填写的部门（后台配置的选项之一） */
  dept?: string;
  activation: 'activated' | 'pending';
  usable?: boolean;
  external_id?: string;
  activated_at?: string;
  source_note?: string;
  platform?: string;
  last_message?: string;
  updated_at?: string;
  created_at: string;
}

export type InstanceStatus =
  | 'pending'
  | 'sent'
  | 'submitted'
  | 'approved'
  | 'rejected'
  | 'overdue'
  | 'expired'
  | 'cancelled';

/* 2026-11-23 执行状态细分（通知 6 项 / 上传 9 项），与后端 _REFINED_STATUS_SQL 同键 */
export type RefinedInstanceStatus =
  | 'push_pending'      /* 通用 · 待推送 */
  | 'upload_pending'    /* 上传 · 待上传 */
  | 'sent'              /* 通知 · 已送达 */
  | 'await_reply'       /* 通知 · 待回复 */
  | 'replied'           /* 通知 · 已回复 */
  | 'notice_expired'    /* 通知 · 未送达 */
  | 'reviewing'         /* 上传 · 已提交（待审核） */
  | 'done'              /* 上传 · 已完成 */
  | 'done_admin'        /* 上传 · 已完成（管理员代交） */
  | 'rejected'          /* 上传 · 已驳回（待重交） */
  | 'overdue'           /* 上传 · 已逾期未交 */
  | 'expired'           /* 上传 · 已失效 */
  | 'cancelled';        /* 通用 · 已取消 */

export interface TaskInstanceItem {
  id: number;
  template_id: number;
  template_name: string;
  kind: TemplateKind;
  period: TemplatePeriod;
  period_key: string;
  is_adhoc?: boolean;
  /* 2026-11-20：「立即推送」模板的实例没有计划执行时刻，执行时间改用 published_at */
  is_manual?: boolean;
  published_at?: string | null;
  last_push_failed_at?: string | null;
  role_id: string;
  role_ids?: string[];
  /* 2026-11-19 需求二：实例创建时刻的角色名快照（模板改绑角色后历史实例不漂移） */
  role_name_snapshot?: string | null;
  phone: string;
  member_name_snap: string;
  dept_snap?: string;
  require_review?: boolean;
  /* 2026-10-30：是否为需人工审核的模板（后端下发）。决定状态文案「已完成」/「审核通过」 */
  need_review?: boolean;
  /* 2026-10-30：模板实际启用的 H5 上传模块（fields/text/image/file），详情按它决定显示哪些区块 */
  modules?: string[];
  attachment_limits?: { image: number; file: number };
  status: InstanceStatus;
  /* 2026-11-23：后端统一下发的细分状态键（列表徽章 / 详情徽章 / 筛选同源） */
  refined_status?: RefinedInstanceStatus;
  /* 2026-11-23：通知回执字段（已回复 / 待回复判定 + 详情「回执确认时间」） */
  receipt_mode?: string | null;
  receipt_at?: string | null;
  receipt_text?: string | null;
  receipt_phrase?: string | null;
  submitted_at: string | null;
  reviewed_by: string | null;
  reviewed_at: string | null;
  reject_reason: string | null;
  deadline_at: string | null;
  /* 2026-10-29：模板的计划执行时间（通知类可能有多个时点），列表「执行时间」列要用 */
  template_remind_at?: string | null;
  template_notice_times?: string[] | string | null;
  owner_id?: number;
  owner_username?: string;
  owner_display_name?: string | null;
  platform?: OfficePlatform;
  /* 2026-11-20：列表接口下发的最近一次提交，source='admin' 即「管理员代交」 */
  latest_submission?: { id?: number; source?: string | null; status?: string | null; created_at?: string | null } | null;
  created_at: string;
}

/* 2026-10-30 审核待办（跨日期聚合）：用户提交待审
   2026-11-12 任务E3：补交申请类随「申请补交」链路下线，只剩用户提交待审 */
export interface PendingReviewItem {
  id: number;
  template_id: string;
  template_name: string;
  kind: TemplateKind;
  role_id?: string;
  phone: string;
  member_name_snap: string;
  dept_snap?: string | null;
  status: string;
  need_review?: boolean;
  late_submit?: boolean;
  deadline_at: string | null;
  submitted_at?: string | null;
  owner_id?: number;
  owner_username?: string;
  owner_display_name?: string | null;
}

export interface SubmissionAttachment {
  ref: string;
  file_name: string;
  mime: string;
  size: number;
  is_image: boolean;
  url: string;
}

export interface SubmissionData {
  id?: number;
  revision?: string;
  instance_id?: number;
  kind?: TemplateKind;
  form_values?: Record<string, string | number | boolean>;
  /** 带中文标签的字段明细（后端按模板 schema 映射好） */
  fields?: Array<{ key: string; label: string; value: string }>;
  note?: string;
  attachments?: SubmissionAttachment[];
  attachment_ref?: string | null;
  attachment_name?: string | null;
  attachment_size?: number | null;
  submitted_at?: string;
  status?: string;
  source?: string;
}

export interface ReminderLogItem {
  id: number;
  instance_id: number;
  slot: string;
  kind?: string;
  retry_no: number;
  planned_at: string;
  attempted_at: string | null;
  sent_at: string | null;
  result: 'sent' | 'need_activate' | 'failed' | 'no_target' | 'skipped' | 'missed';
  error: string | null;
  template_name?: string;
  phone?: string;
  member_name?: string;
}

export interface NoticeViewMedia {
  kind: 'image' | 'file' | 'video' | string;
  name: string;
  url: string;
  size: number;
  mime: string;
}

/* 2026-11-23：通知类实例「实际下发内容与附件」（快照优先，模板当前正文/附件兜底） */
export interface NoticeView {
  title: string;
  body: string;
  published_at?: string | null;
  media: NoticeViewMedia[];
  source: 'snapshot' | 'template';
}

export interface TaskInstanceDetail {
  ok: boolean;
  instance: TaskInstanceItem;
  submission: SubmissionData | null;
  submissions?: Array<{ id: number; status: InstanceStatus; source?: string; created_at: string }>;
  submission_timeline?: Array<{
    id: string;
    submission_id: number;
    at: string;
    kind: 'user_submit' | 'admin_submit' | 'user_edit' | 'admin_edit';
    status: InstanceStatus | null;
  }>;
  reminders: ReminderLogItem[];
  notice_view?: NoticeView | null;
  /* 模板快照（详情页用来把字段 key 还原成中文标签） */
  template?: {
    name?: string;
    kind?: string;
    schema_json?: Array<{
      key: string;
      label: string;
      type?: 'text' | 'number' | 'date' | 'select' | 'boolean';
      max_len?: number;
      unit?: string;
      options?: string[];
    }>;
    spec_json?: { text_label?: string; text_placeholder?: string } | null;
    [k: string]: unknown;
  } | null;
}

export interface InstanceStats {
  ok: boolean;
  total: number;
  by_status: Record<InstanceStatus, number>;
  /* 2026-11-23：细分状态计数（KPI 卡片与下拉筛选同源） */
  refined?: Partial<Record<RefinedInstanceStatus, number>>;
  completion_rate: number;
  on_time_rate: number;
  overdue_rate: number;
}

export interface AdminAuditItem {
  id: number;
  at: string;
  actor: string;
  action: string;
  target: string;
  detail: string;
}

export interface AdminHealth {
  ok: boolean;
  service: string;
  channel: 'ready' | 'unconfigured';
  event_crypto: 'ready' | 'plaintext';
  public_base_url: string;
  is_loopback_public_url: boolean;
}

export function isUploadTaskKind(kind: TemplateKind): boolean {
  return kind !== 'notice';
}
