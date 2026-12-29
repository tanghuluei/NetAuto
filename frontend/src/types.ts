/** 三种角色：管理员 / 审批用户 / 普通用户（viewer，只提交工单） */
export type Role = 'admin' | 'approver' | 'viewer'

export interface User {
  id: number
  username: string
  full_name?: string
  role: Role
  is_active: boolean
  /** 账号来源：local=本地账号，ldap=AD 域（LDAP）同步账号 */
  source?: 'local' | 'ldap' | string
  ldap_dn?: string
  must_change_password?: boolean
  created_at?: string
  updated_at?: string
}

export interface LdapConfig {
  enabled: boolean
  server_url: string
  base_dn: string
  bind_dn: string
  bind_password?: string
  has_bind_password?: boolean
  user_filter: string
  username_attribute: string
  display_name_attribute: string
  default_role: Role
  connect_timeout: number
  sync_ous: string[]
  sync_groups: string[]
  sync_users: string[]
  /** 同步范围单独指定的角色：键为规范化 DN，值为 admin / approver / viewer */
  scope_roles?: Record<string, Role>
}

export interface LdapBrowseNode {
  dn: string
  name: string
  type: 'ou' | 'container' | 'group' | 'user' | 'root'
  is_leaf: boolean
  description?: string
  /** 用户节点明细：登录账号 / 姓名 / AD 账号状态 */
  username?: string
  full_name?: string
  disabled?: boolean
}

export interface LdapBrowseResult {
  parent_dn: string
  items: LdapBrowseNode[]
  /** 当前节点（关键词搜索时为命中结果）中有效用户数量 */
  user_count?: number
  /** 关键词搜索结果时回显的关键词 */
  keyword?: string
  /** 关键词搜索命中数量达到上限时为 true */
  truncated?: boolean
}

export interface LdapSyncStats {
  total: number
  created: number
  updated: number
  disabled: number
  /** 缩小同步范围后从平台删除的范围外同步账号数量 */
  deleted: number
  conflicts: number
  skipped: number
  synced: number
}

export interface LdapSyncRunResult {
  ok: boolean
  /** 手动同步改为后台执行，提交后立即返回 pending=true 与运行记录 ID */
  pending?: boolean
  run_id?: number
  message?: string
  run?: LdapSyncRun
  stats?: LdapSyncStats
}

export interface LdapSyncRun {
  id: number
  /** pending / queued=等待后台执行，running=执行中，success / failed=终态 */
  status: 'pending' | 'queued' | 'running' | 'success' | 'failed' | string
  trigger?: string
  stats?: Partial<LdapSyncStats> & Record<string, any>
  error?: string
  created_by?: string
  created_at?: string
  started_at?: string
  finished_at?: string
  heartbeat_at?: string
}

export interface LoginResponse {
  access_token: string
  token_type: string
  /** Access Token 有效期（秒），用于前端提前续期 */
  expires_in?: number
  /** 当前 Refresh 会话滑动过期时间（ISO 时间字符串） */
  refresh_expires_at?: string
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
  region: string
  device_type: string
  protocol: string
  /** 设备来源：manual=手动创建/导入，discovery=定时任务自动发现自动加入（名称与型号均可编辑） */
  source?: string
  username: string
  has_password: boolean
  has_enable_password: boolean
  model?: string
  description?: string
  created_at?: string
  updated_at?: string
}

export interface DeviceOptions {
  regions: string[]
  device_types: string[]
}

export interface DeviceExecResult {
  ok: boolean
  outputs: Array<{ command: string; output: string }>
  failed_command?: string
  error?: string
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
  body?: string
  variables?: string[]
  list_variables?: string[]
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
  body?: string
  variables?: string[]
  list_variables?: string[]
  created_at?: string
  updated_at?: string
  versions: TemplateVersion[]
  latest_version_id: number | null
}

export interface BatchDeployTask {
  id: number
  name: string
  status: string
  raw_config?: string
  total: number
  succeeded: number
  failed: number
  skipped: number
  max_concurrency: number
  stop_on_error: boolean
  backup_before_deploy: boolean
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  /** 最近一次后台任务心跳时间，用于僵尸任务回收判断 */
  heartbeat_at?: string | null
  message?: string
}

export interface BatchDeployTarget {
  id: number
  device_id: number
  device_name: string
  device_ip?: string
  status: string
  message?: string
  log?: string
  log_path?: string
  backup_id?: number | null
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
}

export interface BatchDeployDetail extends BatchDeployTask {
  targets: BatchDeployTarget[]
}

export interface CollectorVariant {
  id?: number
  vendor: string
  command: string
  textfsm_template: string
  /** TextFSM 表头字段中文映射：键为字段名，值为用户填写的中文 */
  textfsm_header_cn?: Record<string, string>
}

export interface Collector {
  id: number
  name: string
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
  heartbeat_at?: string | null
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
  username?: string
  has_password?: boolean
  status: string
  total_files: number
  total_bytes: number
  transferred_bytes: number
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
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
  heartbeat_at?: string | null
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
  heartbeat_at?: string | null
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
  /** 自定义检查项组合表达式，序号从 1 开始，如 1 and (2 or 3) */
  expression?: string
  items: ConfigCheckItem[]
}

/** 分支判断条件匹配方式：包含 / 正则 / 取反（不包含、不正则）/ 块内为空 */
export type ConfigCheckConditionMode =
  | 'contains'
  | 'regex'
  | 'not_contains'
  | 'not_regex'
  | 'empty'

export interface ConfigCheckBranch {
  id?: number
  sort_order?: number
  /** 分支判断条件：判断块内是否存在某段配置，命中后才检查本分支的检查项 */
  condition_content: string
  condition_mode: ConfigCheckConditionMode
  /** 分支检查项组合表达式，留空时默认全部检查项按「且」组合 */
  expression?: string
  /** 分支检查项可为空，此时判断条件命中即视为分支通过 */
  items: ConfigCheckItem[]
}

export interface ConfigCheckRule {
  id: number
  name: string
  created_by?: string
  created_at?: string
  updated_at?: string
  /** unified=统一规则（可同时配置整份配置步骤与配置块分支）；兼容旧值 */
  check_type?: 'unified' | 'text' | 'block'
  block_start_content?: string
  block_start_mode?: 'contains' | 'regex'
  block_end_content?: string
  block_end_mode?: 'contains' | 'regex'
  /** 整份配置检查的步骤 */
  steps: ConfigCheckStep[]
  /** 配置块检查的分支判断（判断条件 + 检查项） */
  branches?: ConfigCheckBranch[]
  branch_count?: number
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
  expression?: string
  expression_error?: string
  passed: boolean
  items: ConfigCheckItemResult[]
}

export interface ConfigCheckBranchResult {
  index: number
  /** 分支判断条件命中结果（判断条件不作为正常检查项展示） */
  condition: ConfigCheckItemResult
  passed: boolean
  /** 分支检查项组合表达式 */
  expression?: string
  expression_error?: string
  items?: ConfigCheckItemResult[]
  /** 兼容上一版分支明细：判断条件命中后执行的步骤列表 */
  steps?: ConfigCheckStepResult[]
}

export interface ConfigCheckBlockResult {
  index: number
  name: string
  header: string
  /** 块内是否没有任何有效子配置 */
  empty?: boolean
  passed: boolean
  failed_step: number | null
  /** 配置块分支判断明细（任意一个分支通过则块通过） */
  branches?: ConfigCheckBranchResult[]
  /** 兼容历史明细：旧版块检查步骤直接挂在块上 */
  steps?: ConfigCheckStepResult[]
}

export interface ConfigCheckDetail {
  check_type?: 'unified' | 'text' | 'block'
  passed: boolean
  failed_step?: number | null
  /** 统一规则：是否配置了整份配置步骤 / 配置块分支 */
  has_blocks?: boolean
  has_steps?: boolean
  /** 整份配置部分是否通过（只检查未被配置块覆盖的配置文本） */
  text_passed?: boolean | null
  /** 配置块部分是否通过 / 未命中任何配置块时是否忽略配置块部分 */
  block_passed?: boolean
  block_ignored?: boolean
  steps?: ConfigCheckStepResult[]
  /** 配置块检查：匹配到的配置块数量 / 未通过数量 / 逐块明细 */
  matched_count?: number
  failed_count?: number
  blocks?: ConfigCheckBlockResult[]
  block?: {
    start_content: string
    start_mode: string
    end_content: string
    end_mode: string
  }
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
  heartbeat_at?: string | null
}

export interface ConfigCheckRun {
  id: number
  rule_id?: number | null
  rule_name: string
  device_ids?: number[]
  source: 'live' | 'backup' | string
  /** 本次检查并发数（1~32） */
  max_concurrency?: number
  status: string
  total: number
  passed: number
  failed: number
  message?: string
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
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
  type: 'int' | 'bool' | 'str' | 'select' | 'multi_select' | 'password'
  value: any
  default: any
  min?: number
  max?: number
  options?: string[]
  description?: string
  /** 密码类配置：是否已保存凭据；value 为管理员设置接口返回的明文，前端默认掩码展示 */
  has_value?: boolean
}

export interface FileServerServiceStatus {
  enabled: boolean
  running: boolean
  port: number
  error: string
  /** FTP 专属字段 */
  username?: string
  passive_ports?: string
}

export interface FileServerStatus {
  root_dir: string
  ftp: FileServerServiceStatus
  tftp: FileServerServiceStatus
  /** 独立文件服务器进程心跳状态 */
  online?: boolean
  message?: string
  hostname?: string
  pid?: number
  started_at?: string | null
  heartbeat_at?: string | null
  config_hash?: string
}

/** 管理员保存的全局默认布局（表格列宽 + 分页大小） */
export interface UiLayoutDefaults {
  version: number
  page_sizes: Record<string, number>
  table_widths: Record<string, Record<string, number>>
  updated_by?: string
  updated_at?: string
}

export interface UiLayoutDefaultsPayload {
  page_sizes: Record<string, number>
  table_widths: Record<string, Record<string, number>>
}

export interface PublicSettings {
  /** 业务工单开关与当前用户审批权限 */
  network: NetworkPublicSettings
}

export interface DangerFinding {
  line: number
  content: string
  reason: string
}

export interface DangerCheckResult {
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

export type ScheduledTaskKind =
  | 'backup'
  | 'inspect'
  | 'save'
  | 'collector'
  | 'transfer_cleanup'
  | 'history_cleanup'
  | 'discover'
  | 'ldap_sync'

export type DiscoverPolicyMatchMode = 'any' | 'all'
export type DiscoverIpOperator = '' | 'eq' | 'ne' | 'in_network' | 'not_in_network'
export type DiscoverTextOperator = '' | 'contains' | 'eq' | 'not_contains' | 'regex'
export type DiscoverVendorOperator = '' | 'eq' | 'ne'

/** 自动发现分类策略：按顺序匹配，首个命中的启用策略决定设备区域与类型 */
export interface DiscoverPolicy {
  id?: number
  sort_order?: number
  name: string
  enabled: boolean
  match_all: boolean
  match_mode: DiscoverPolicyMatchMode
  ip_operator: DiscoverIpOperator
  ip_value: string
  name_operator: DiscoverTextOperator
  name_value: string
  vendor_operator: DiscoverVendorOperator
  vendor_value: string
  model_operator: DiscoverTextOperator
  model_value: string
  region: string
  device_type: string
}

export interface DiscoverPolicyPreviewResult {
  matched: boolean
  policy_index: number | null
  policy_name: string
  region: string
  device_type: string
  message: string
}

export interface ScheduledTask {
  id: number
  name: string
  kind: ScheduledTaskKind | string
  collector_ids: number[]
  device_ids: number[]
  device_names: string[]
  cron: string
  enabled: boolean
  /** 保留天数：transfer_cleanup（默认 3 天）/ history_cleanup（默认 90 天）使用 */
  retention_days?: number
  /** 任务并发数（1~32，transfer_cleanup / history_cleanup / ldap_sync 不使用） */
  max_concurrency?: number
  discover_targets?: string
  /** ssh | telnet | snmp | snmp+cli（SNMP + CLI 混合，按 SNMP → SSH → Telnet 回退） */
  discover_protocol?: string
  discover_port?: number
  /** snmp+cli 的 SSH / Telnet 端口：对应阶段扫描用，命中后也作为设备管理登录端口（SNMP 命中按 ssh + SSH 端口加入） */
  discover_ssh_port?: number
  discover_telnet_port?: number
  discover_username?: string
  /** @deprecated 旧版自动发现并发字段，仅兼容历史数据；统一使用 max_concurrency */
  discover_concurrency?: number
  has_discover_password?: boolean
  has_discover_enable_password?: boolean
  has_discover_community?: boolean
  /** 自动发现分类策略：至少一条启用策略，按 sort_order 从上到下匹配 */
  discover_policies?: DiscoverPolicy[]
  /** 自动发现设备自动加入设备管理：登录协议 / 端口 / 账号（SSH / Telnet 沿用扫描字段；仅纯 SNMP 单独填写，snmp+cli 不再使用登录协议 / 端口，按实际命中通道与 SSH / Telnet 端口加入） */
  discover_login_protocol?: string
  discover_login_port?: number
  discover_login_username?: string
  has_discover_login_password?: boolean
  has_discover_login_enable_password?: boolean
  last_run_at?: string | null
  next_run_at?: string | null
}

export interface ScheduledTaskRun {
  id: number
  scheduled_task_id: number | null
  scheduled_task_name: string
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
  heartbeat_at?: string | null
}

export interface SystemInfo {
  app_name: string
  version: string
  app_env: string
  /** 运行模式：配置值（eager / celery），对应环境变量 RUNTIME_MODE */
  runtime_mode: string
  /** 统一任务模式：celery / degraded_local / recovering（分发、调度、设备锁共用） */
  task_mode?: string
  task_reason?: string
  task_degraded_since?: string | null
  task_grace_remaining_seconds?: number
  fallback_pending?: number
  local_scheduler_running?: boolean
  /** Celery Beat 心跳是否存活；eager 模式为 null 表示不适用 */
  beat_alive?: boolean | null
  /** Celery Beat 心跳链路详情（心跳时间、TTL 与异常可能原因），用于标签悬停提示 */
  beat_detail?: string | null
  /** Redis 端口是否可达；eager 模式为 null 表示不适用 */
  redis_reachable?: boolean | null
  /** Redis 地址（仅 host:port，不含账号密码） */
  redis_address?: string | null
  /** 设备锁实际后端：redis / local / blocked */
  lock_backend?: string
  lock_reason?: string
  /** 各类异步任务中排队或执行中的总数 */
  active_task_count?: number
  /** 已启用的定时任务数 */
  scheduled_enabled_count?: number
  /** 最近一次定时任务触发时间 */
  scheduled_last_run_at?: string | null
  database: string
  /** SQLite 数据库文件大小（字节）；PostgreSQL 为 null */
  database_size_bytes?: number | null
  timezone: string
  server_time: string
  device_count: number
  backup_count: number
  user_count?: number
  active_user_count?: number
  mock_driver_enabled: boolean
  /** 宿主与进程运行环境信息 */
  hostname?: string
  pid?: number
  os_info?: string
  python_version?: string
  started_at?: string
  uptime_seconds?: number
  data_dir?: string
  disk_total_bytes?: number | null
  disk_free_bytes?: number | null
}

/** 单个后端服务的日志文件信息（logs/backend.log/<服务名>/<服务名>.log） */
export interface ServiceLogInfo {
  service: string
  path: string
  exists: boolean
  size: number
}

export interface LogInfo {
  log_dir: string
  /** 后端服务日志总目录 logs/backend.log */
  backend_log_dir: string
  /** 前端日志文件 logs/frontend.log/frontend.log */
  frontend_log: string
  frontend_log_exists: boolean
  frontend_log_size: number
  /** 各后端服务的日志文件信息 */
  service_logs: ServiceLogInfo[]
  /** 日志固定每天 00:00 按天轮转，当前保留日志天数（90~720） */
  retention_days: number
}

export interface DashboardSummary {
  devices: { total: number }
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
  detail?: any
  ip?: string
  timestamp?: string
}

/** 运行日志条目：由后端实时读取 backend.log 转换生成，不存储数据库 */
export interface RuntimeLogItem {
  id: number
  timestamp: string
  level: string
  level_label: string
  service: string
  service_label: string
  logger?: string
  message: string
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
  /** 可选 WiFi 名称（支持多个）：汇总后作为工单申请 WiFi 名称下拉选项 */
  wifi_names?: string[]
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

export interface NetworkDeployTarget {
  id: number
  task_id: number
  target_type: string
  target_id: number
  target_name: string
  target_ip: string
  target_port?: number | null
  protocol: string
  brand_model?: string
  endpoint_key?: string
  status: string
  command?: string
  message?: string
  result_details?: NetworkDeployResult[]
  log_path?: string
  log?: string
  attempt_count?: number
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
}

export interface NetworkDeployTask {
  id: number
  module: NetworkModule
  request_id?: number | null
  action: 'deploy' | 'undo' | string
  status: string
  idempotency_key?: string
  parent_task_id?: number | null
  attempt: number
  total: number
  succeeded: number
  failed: number
  skipped: number
  created_by?: string
  message?: string
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
  created_at?: string | null
  targets?: NetworkDeployTarget[]
  results?: NetworkDeployResult[]
}

export interface NetworkDeploySubmitResponse {
  message: string
  status: string
  task_id?: number | null
  task?: NetworkDeployTask | null
  results?: NetworkDeployResult[]
  auto_deployed?: boolean
  deploy_status?: string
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
  deploy_message?: string
  deploy_log?: NetworkDeployResult[]
  // 独立撤销状态：''=未撤销/无需撤销 / undoing / undone / undo_failed
  undo_status?: string
  undo_task_id?: number | null
  undone_at?: string | null
  // 是否仍有未撤销的设备配置（为 true 时必须先撤销才允许删除）
  needs_undo?: boolean
  can_delete?: boolean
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
  deploying: number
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
  undo_status?: string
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

export interface NetworkBusinessLogItem {
  timestamp: string
  level: string
  module: string
  operator: string
  device: string
  status: string
  status_label?: string
  command: string
  message: string
}

export interface NetworkBusinessLogResult {
  items: NetworkBusinessLogItem[]
  total: number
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


// ---------- 服务器管理 - 内置 RADIUS 与外部 RADIUS 对接 ----------
export type RadiusVendor = 'cisco' | 'huawei' | 'h3c' | 'ruijie' | 'generic'
export type RadiusPrimarySource = 'builtin' | 'external'

export interface RadiusRuntimeStatus {
  online: boolean
  message: string
  hostname: string
  pid: number
  bind_host?: string
  auth_port: number
  acct_port: number
  started_at?: string | null
  heartbeat_at?: string | null
  // 已生效监听配置摘要与最近一次热重载结果
  listen_config_hash?: string
  config_reloaded_at?: string | null
  last_reload_error?: string
  auth_requests: number
  auth_accepts: number
  auth_rejects: number
  auth_challenges: number
  auth_errors: number
  acct_requests: number
  acct_accepts: number
  acct_errors: number
  dedup_hits: number
  dropped_rate_limit: number
  dropped_overload: number
}

export interface RadiusBuiltinConfig {
  enabled: boolean
  bind_host: string
  auth_port: number
  acct_port: number
  has_default_secret: boolean
  default_vendor: RadiusVendor
  allow_local: boolean
  allow_ldap: boolean
  auth_order: 'local_first' | 'ldap_first'
  updated_by?: string
  runtime: RadiusRuntimeStatus
}

export interface RadiusFailoverConfig {
  primary_source: RadiusPrimarySource
  probe_interval_seconds: number
  probe_timeout_seconds: number
  proxy_timeout_seconds: number
  // 多台外部 RADIUS 转发共享的整体时间预算与可选转发源 IP
  proxy_total_timeout_seconds: number
  proxy_source_ip: string
  updated_by?: string
  builtin_available: boolean
  builtin_enabled: boolean
  external_enabled_total: number
  external_online_total: number
}

export interface RadiusExternalServer {
  id: number
  name: string
  host: string
  auth_port: number
  acct_port: number
  has_shared_secret: boolean
  priority: number
  enabled: boolean
  description?: string
  online: boolean
  latency_ms: number
  last_probe_at?: string | null
  heartbeat_at?: string | null
  last_error?: string
  // 最近一次成功探测方式：status-server / access-request
  probe_method?: string
  consecutive_failures: number
  created_at?: string
  updated_at?: string
}

export interface RadiusNasClient {
  id: number
  name: string
  ip_cidr: string
  vendor: RadiusVendor
  vendor_label?: string
  has_shared_secret: boolean
  enabled: boolean
  description?: string
  created_at?: string
  updated_at?: string
}

export interface RadiusPolicy {
  id: number
  name: string
  priority: number
  match_type: 'all' | 'user' | 'group' | 'role'
  match_value?: string
  action: 'allow' | 'deny'
  privilege: number
  vlan_id: number
  filter_id?: string
  session_timeout: number
  idle_timeout: number
  custom_attrs?: Array<{ vendor: number; attr: number; type: 'string' | 'integer' | 'ipaddr'; value: any }>
  enabled: boolean
  remark?: string
  created_at?: string
  updated_at?: string
}

export interface RadiusSession {
  id: number
  nas_client_id?: number | null
  nas_name?: string
  session_id: string
  username: string
  nas_ip?: string
  nas_identifier?: string
  calling_station_id?: string
  called_station_id?: string
  framed_ip?: string
  status: string
  started_at?: string | null
  last_update_at?: string | null
  stopped_at?: string | null
  acct_session_time: number
  input_octets: number
  output_octets: number
  terminate_cause?: string
  detail?: Record<string, any>
}

export interface RadiusAuditLog {
  id: number
  nas_client_id?: number | null
  nas_name?: string
  username?: string
  event_type: string
  status: string
  reply_code?: number | null
  reply_message?: string
  nas_ip?: string
  nas_identifier?: string
  calling_station_id?: string
  called_station_id?: string
  session_id?: string
  detail?: Record<string, any>
  created_by?: string
  created_at?: string
  heartbeat_at?: string | null
}

// ---------- 外部通知 ----------
export interface NotificationChannel {
  id: number
  name: string
  channel_type: 'email' | 'webhook' | 'wecom' | 'dingtalk' | 'feishu'
  enabled: boolean
  config: Record<string, any>
  secret_flags: Record<string, boolean>
  description?: string
  created_at?: string
  updated_at?: string
}

export interface NotificationLog {
  id: number
  channel_id?: number | null
  channel_name?: string
  channel_type?: string
  title: string
  content: string
  status: string
  error?: string
  response?: string
  created_by?: string
  created_at?: string
  finished_at?: string | null
  heartbeat_at?: string | null
}

// ---------- 报表中心 ----------
export interface ReportSection {
  title: string
  headers: string[]
  rows: any[][]
}

export interface ReportRecord {
  id: number
  name: string
  report_type: 'config' | 'compliance' | 'audit' | 'inspection'
  report_type_label?: string
  status: string
  params: Record<string, any>
  summary: Record<string, any>
  error?: string
  created_by?: string
  created_at?: string
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
  content?: { sections?: ReportSection[] }
}
