/** 三种角色：管理员 / 审批用户 / 普通用户（viewer，只提交工单） */
export type Role = 'admin' | 'approver' | 'viewer'

export interface User {
  id: number
  username: string
  full_name?: string
  email?: string
  role: Role
  is_active: boolean
  must_change_password?: boolean
  created_at?: string
  updated_at?: string
}

export interface LoginResponse {
  access_token: string
  token_type: string
  user: User
}

export interface Paginated<T> {
  items: T[]
  total: number
}

export interface Vendor {
  code: string
  label: string
  default_port: number
  protocols: string[]
  show_config: string
  save_command: string
}

export interface Device {
  id: number
  name: string
  host: string
  port: number
  vendor: string
  protocol: string
  username: string
  has_password: boolean
  has_enable_password: boolean
  model?: string
  serial?: string
  status: string
  last_seen_at?: string | null
  last_message?: string
  description?: string
  created_at?: string
  updated_at?: string
}

export interface DeviceTestResult {
  ok: boolean
  message: string
  output?: string
}

export interface DeviceExecResult {
  ok: boolean
  outputs: Array<{ command: string; output: string }>
}

export interface TemplateLatestVersion {
  id: number
  version: string
  changelog?: string
  created_by?: string
  created_at?: string
}

export interface TemplateItem {
  id: number
  name: string
  vendor: string
  body?: string
  variables?: string[]
  list_variables?: string[]
  has_generated_config?: boolean
  generated_at?: string | null
  created_at?: string
  updated_at?: string
  latest_version: TemplateLatestVersion | null
  version_count: number
}

export interface TemplateVersion {
  id: number
  version: string
  body?: string
  /** 后端返回对象，编辑时会被转换成 JSON 文本 */
  variables_schema?: string | Record<string, any>
  changelog?: string
  created_by?: string
  created_at?: string
}

export interface TemplateDetail {
  id: number
  name: string
  vendor: string
  body?: string
  variables?: string[]
  list_variables?: string[]
  generated_config?: string
  has_generated_config?: boolean
  generated_at?: string | null
  created_at?: string
  updated_at?: string
  versions: TemplateVersion[]
  latest_version_id: number | null
}

export interface BatchDeployTask {
  id: number
  name: string
  status: string
  mode?: string
  template_version_id?: number | null
  variables?: any
  raw_config?: string
  total: number
  succeeded: number
  failed: number
  skipped: number
  max_concurrency: number
  stop_on_error: boolean
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  message?: string
}

export interface BatchDeployTarget {
  id: number
  device_id: number
  device_name: string
  status: string
  message?: string
  rendered_config?: string
  diff?: string
  log?: string
  log_path?: string
  backup_id?: number | null
  started_at?: string | null
  finished_at?: string | null
}

export interface BatchDeployDetail extends BatchDeployTask {
  targets: BatchDeployTarget[]
}

export interface CollectorVariant {
  id?: number
  vendor: string
  command: string
  textfsm_template: string
}

export interface Collector {
  id: number
  name: string
  description?: string
  variants: CollectorVariant[]
  vendors: string[]
  created_at?: string
}

export interface TransferTarget {
  id: number
  device_id: number
  device_name: string
  device_host?: string
  file_name: string
  local_path?: string
  remote_path?: string
  file_size?: number
  transferred?: number
  speed?: number
  status: string
  message?: string
  started_at?: string | null
  finished_at?: string | null
}

export interface TransferJob {
  id: number
  name: string
  protocol: string
  direction: string
  remote_path: string
  local_dir?: string
  port?: number | null
  concurrency: number
  status: string
  total_files: number
  total_bytes: number
  transferred_bytes: number
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  message?: string
}

export interface TransferDetail extends TransferJob {
  targets: TransferTarget[]
}

export interface CollectorRunOutput {
  name: string
  command: string
  parser: string
  parsed?: any
  error?: string
}

export interface CollectorRun {
  id: number
  collector_id: number
  collector_name?: string
  device_id: number
  device_name?: string
  status: string
  result: { outputs: CollectorRunOutput[] } | null
  log?: string
  log_path?: string
  error?: string
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
}

export interface CollectionTask {
  id: number
  name: string
  status: string
  collector_ids: number[]
  device_ids: number[]
  max_concurrency?: number
  total?: number
  succeeded?: number
  failed?: number
  skipped?: number
  running?: number
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
}

export interface CollectionTaskDetail extends CollectionTask {
  runs: CollectorRun[]
}


export interface ConfigCheckItem {
  id?: number
  content: string
  mode: 'contains' | 'regex'
}

export interface ConfigCheckStep {
  id?: number
  step_no?: number
  relation: 'and' | 'or'
  remark?: string
  items: ConfigCheckItem[]
}

export interface ConfigCheckRule {
  id: number
  name: string
  description?: string
  created_by?: string
  created_at?: string
  updated_at?: string
  steps: ConfigCheckStep[]
  step_count: number
  item_count: number
}

export interface ConfigCheckItemResult {
  content: string
  mode: string
  matched: boolean
  error?: string
}

export interface ConfigCheckStepResult {
  step_no: number
  relation: string
  remark?: string
  passed: boolean
  items: ConfigCheckItemResult[]
}

export interface ConfigCheckDetail {
  passed: boolean
  failed_step: number | null
  steps: ConfigCheckStepResult[]
  /** 实际读取配置的来源：live=实时抓取 / backup=最近备份 */
  source?: 'live' | 'backup' | string
  /** 发生回退时的说明，例如“实时抓取失败，已回退到最近一次备份” */
  fallback?: string
}

export interface ConfigCheckResult {
  id: number
  run_id: number
  device_id?: number | null
  device_name: string
  status: string
  message?: string
  detail?: ConfigCheckDetail | null
  started_at?: string | null
  finished_at?: string | null
}

export interface ConfigCheckRun {
  id: number
  rule_id?: number | null
  rule_name: string
  source: 'live' | 'backup' | string
  status: string
  total: number
  passed: number
  failed: number
  message?: string
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
}

export interface ConfigCheckRunDetail extends ConfigCheckRun {
  results: ConfigCheckResult[]
}

export interface Backup {
  id: number
  device_id: number
  device_name?: string
  address?: string
  source?: string
  sha256?: string
  size?: number
  created_by?: string
  created_at?: string
  is_changed?: boolean
  content?: string
}

export interface DiffSegment {
  text: string
  changed: boolean
}

export type DiffRowType = 'equal' | 'insert' | 'delete' | 'replace'

export interface DiffRow {
  type: DiffRowType
  left_no: number | null
  right_no: number | null
  left_text: string
  right_text: string
  left_segments?: DiffSegment[]
  right_segments?: DiffSegment[]
}

export interface DiffStats {
  added: number
  removed: number
  changed: number
  unchanged: number
}

export interface BackupDiff {
  left: Backup
  right: Backup
  left_id: number
  right_id: number
  same_device: boolean
  stats: DiffStats
  rows: DiffRow[]
  truncated: boolean
  diff?: string
  left_created_at?: string
  right_created_at?: string
}

export interface SystemSettingItem {
  key: string
  group: string
  group_label: string
  label: string
  type: 'int' | 'bool' | 'str' | 'select'
  value: any
  default: any
  min?: number
  max?: number
  options?: string[]
  description?: string
}

export interface PublicSettings {
  batch_deploy_poll_interval: number
  collection_poll_interval: number
  dashboard_poll_interval: number
  password_min_length: number
  force_change_on_first_login: boolean
  task_default_max_concurrency: number
  task_default_stop_on_error: boolean
  danger_check_enabled: boolean
  /** 业务工单开关与当前用户审批权限 */
  network: NetworkPublicSettings
}

export interface DangerFinding {
  line: number
  content: string
  reason: string
}

export interface DangerCheckResult {
  enabled: boolean
  rendered?: string
  findings: DangerFinding[]
}

export interface DeviceImportResult {
  total: number
  success: number
  skipped: number
  failed: number
  errors: Array<{ row: number; name?: string; host?: string; message: string }>
}

export type ScheduleKind = 'backup' | 'inspect' | 'save' | 'collector'

export interface Schedule {
  id: number
  name: string
  kind: ScheduleKind | string
  collector_ids: number[]
  device_ids: number[]
  device_names: string[]
  cron: string
  enabled: boolean
  last_run_at?: string | null
  next_run_at?: string | null
}

export interface ScheduleRun {
  id: number
  schedule_id: number | null
  schedule_name: string
  kind: string
  trigger: string
  status: string
  total: number
  succeeded: number
  failed: number
  message?: string
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
}

export interface SystemInfo {
  app_name: string
  version: string
  app_env: string
  task_mode: string
  database: string
  timezone: string
  server_time: string
  device_count: number
  backup_count: number
  mock_driver_enabled: boolean
}

export interface LogInfo {
  log_dir: string
  app_log: string
  app_log_exists: boolean
  app_log_size: number
  rotation: string
  when: string
  max_bytes: number
  backup_count: number
}

export interface DashboardSummary {
  devices: { total: number; online: number; offline: number; unknown: number }
  tasks: { total: number; running: number; success: number; failed: number }
  success_rate?: number
  vendors: Array<{ vendor: string; count: number }>
  recent_tasks: BatchDeployTask[]
  recent_backups: Backup[]
  today: { tasks: number; backups: number }
  /** 业务工单概览（按角色统计） */
  network?: NetworkDashboardSummary
}

export interface SystemLog {
  id: number
  username: string
  action: string
  target_type?: string
  target_id?: string | number
  detail?: any
  ip?: string
  timestamp?: string
}

// ---------- 业务工单 ----------

export type NetworkModule = 'mac_whitelist' | 'ip_binding' | 'international'

export interface NetworkPublicSettings {
  mac_whitelist_require_approval: boolean
  ip_binding_require_approval: boolean
  international_require_approval: boolean
  mac_whitelist_deploy_confirm: boolean
  ip_binding_deploy_confirm: boolean
  international_deploy_confirm: boolean
  can_approve: Record<NetworkModule, boolean>
}

export interface NetworkDevice {
  id: number
  name: string
  management_ip: string
  protocol: string
  ssh_port: number
  login_user: string
  has_password: boolean
  has_enable_password: boolean
  device_type: string
  brand_model: string
  location_tags: string[]
  description?: string
  created_at?: string
  updated_at?: string
}

export interface DhcpServer {
  id: number
  name: string
  ip: string
  login_user: string
  has_password: boolean
  model: string
  biz_type: string
  campus: string
  subnets: string[]
  description?: string
  created_at?: string
  updated_at?: string
}

export interface CommandTemplateItem {
  id: number
  name: string
  /** 命令类型：deploy=下发 / undo=撤销 */
  device_type: string
  /** 申请类型：mac_whitelist / ip_binding / international */
  business_type: NetworkModule
  template_content: string
  model: string
  mac_format: string
  description?: string
  is_builtin: boolean
  created_at?: string
  updated_at?: string
}

export interface NetworkDeployResult {
  device_id?: number | null
  device_name?: string
  template_name?: string
  status: string
  message?: string
  command?: string
  timestamp?: string
}

export interface NetworkRequest {
  id: number
  module: NetworkModule
  status: string
  reason: string
  applicant_id: number
  applicant_name: string
  approver_id?: number | null
  approver_name?: string
  approval_comment?: string
  approved_at?: string | null
  deploy_log?: NetworkDeployResult[]
  created_at?: string
  updated_at?: string
  // 各模块字段，按 module 存在其中一部分
  mac_address?: string
  ip_address?: string
  user_name?: string
  biz_type?: string
  locations?: string[]
  wifi_name?: string
  campus?: string
  scope_id?: string
  dhcp_server_id?: number | null
  dhcp_server_name?: string
}

export interface NetworkPreviewCommand {
  template_name: string
  command: string
}

export interface NetworkPreviewTarget {
  device_id: number
  device_name: string
  management_ip: string
  commands: NetworkPreviewCommand[]
}

export interface NetworkDeployPreview {
  module: NetworkModule
  item: NetworkRequest
  dhcp_config?: {
    server_name: string
    server_address: string
    server_user: string
    campus: string
    scope_id: string
    server_count: number
  }
  target_devices?: Array<{
    id: number
    name: string
    management_ip: string
    device_type: string
    brand_model: string
  }>
  commands: NetworkPreviewTarget[]
}

export interface NetworkModuleStats {
  pending: number
  approved: number
  deployed: number
  failed: number
  rejected: number
  total: number
}

export interface NetworkTaskItem {
  module: NetworkModule
  type_label: string
  id: number
  title: string
  biz_type?: string
  location?: string
  status?: string
  action?: 'approve' | 'deploy'
  created_at?: string
}

export interface NetworkStats {
  scope: 'all' | 'mine'
  modules: Record<NetworkModule, NetworkModuleStats>
  totals: NetworkModuleStats
}

export interface NetworkDashboardSummary extends NetworkStats {
  my_requests: NetworkTaskItem[]
  pending_tasks: NetworkTaskItem[]
}

export interface NetworkImportError {
  row: number
  errors: string[]
  data?: Record<string, any>
}

export interface NetworkImportResult {
  success_count: number
  error_count: number
  errors: NetworkImportError[]
}

export interface NetworkDeployLogResult {
  items: string[]
  total_lines: number
  matched_lines: number
}

/** 统一时间展示，空值显示为 '-' */
export function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '-' : date.toLocaleString()
}

/** 将对象/数组格式化为 JSON 文本，已是字符串时原样展示 */
export function formatJson(value: any): string {
  if (value === null || value === undefined || value === '') return '-'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
