"""统一 API 失败响应与可公开错误详情。"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse


HTTP_ERROR_DEFAULTS = {
    400: ("BAD_REQUEST", "请求格式不正确"),
    401: ("UNAUTHORIZED", "需要有效的 API 密钥"),
    403: ("PERMISSION_DENIED", "没有权限执行此操作"),
    404: ("NOT_FOUND", "请求的资源不存在"),
    405: ("METHOD_NOT_ALLOWED", "不支持此请求方法"),
    409: ("CONFLICT", "请求与当前资源状态冲突"),
    413: ("PAYLOAD_TOO_LARGE", "请求内容超过允许大小"),
    415: ("UNSUPPORTED_MEDIA_TYPE", "不支持此媒体类型"),
    422: ("INVALID_INPUT", "请求参数无效"),
    429: ("TOO_MANY_REQUESTS", "请求过于频繁"),
    500: ("INTERNAL_ERROR", "服务器内部错误"),
    501: ("NOT_IMPLEMENTED", "当前不支持此操作"),
    502: ("BAD_GATEWAY", "上游服务请求失败"),
    503: ("SERVICE_UNAVAILABLE", "服务暂不可用"),
    504: ("GATEWAY_TIMEOUT", "上游服务响应超时"),
}

DOMAIN_ERROR_MESSAGES = {
    "NOTEBOOK_VERSION_CONFLICT": "笔记已被另一个窗口修改，请重新读取并合并",
    "NOTEBOOK_SOURCE_CHANGED": "高级设定变了，需重新确认来源",
    "NOTEBOOK_APPLY_IN_PROGRESS": "当前角色已有应用任务",
    "NOTEBOOK_OPERATION_CONFLICT": "同一操作ID被用于不同请求",
    "NOTEBOOK_APPLY_INTERRUPTED": "应用未提交，请使用新的操作ID重试",
    "NOTEBOOK_OPERATION_EXPIRED": "原操作结果已过保留期，请先读取当前笔记",
    "NOTEBOOK_OPERATION_STATE_DIVERGED": "文件回执与数据库恢复状态不一致，请重新读取并确认",
    "NOTEBOOK_CANDIDATE_USED": "反向整理候选已采纳",
    "NOTEBOOK_CANDIDATE_EXPIRED": "反向整理候选已失效",
    "NOTEBOOK_INVALID": "笔记文件或章节结构无效",
    "NOTEBOOK_VERSION_UNSUPPORTED": "不支持的笔记版本",
    "ROLE_PACKAGE_VERSION_UNSUPPORTED": "不支持的角色包读取版本",
    "NOTEBOOK_VALIDATION_FAILED": "角色设定还缺少必要内容，请补齐标记章节",
    "GENERATION_SESSION_NOT_FOUND": "这个角色没有进行中的生成会话",
    "GENERATION_SESSION_EXISTS": "这个角色已有生成会话，请继续或先放弃",
    "GENERATION_ROLE_NOT_ELIGIBLE": "这个角色不能使用生成链，请用角色笔记本编辑",
    "GENERATION_STEP_NOT_READY": "前面的步骤还没有采纳",
    "GENERATION_INPUT_CONFLICT": "前面的步骤已经变化，请基于最新采纳结果重新生成",
    "GENERATION_REVISION_CONFLICT": "这一步已被另一个窗口修改，请重新读取",
    "GENERATION_OPERATION_CONFLICT": "同一操作ID被用于不同请求",
    "GENERATION_BUSY": "这个角色已有进行中的生成或写入",
    "GENERATION_STEP_STALE": "有步骤因上游重新采纳而待确认，请重新生成或保持原样",
    "GENERATION_INTERRUPTED": "写入在提交前被取消，请使用新的操作ID重试",
    "GENERATION_CANDIDATE_EXPIRED": "候选已失效，请重新生成",
    "GENERATION_CANDIDATE_INVALID": "候选内容不符合该步骤的字段要求",
    "GENERATION_PERSON_INVENTED": "候选里出现了你没有提供的人物，已整份拒绝",
    "ACTIVITY_TEXT_SLOT_MISMATCH": "活动文案与占用的时段不一致",
    "GENERATION_IMAGE_UNSUPPORTED": "当前供应商不接受图片，请改用文字描述",
    "GENERATION_ASSEMBLY_INVALID": "组装后的角色包未通过校验或真实加载",

    "CHANNEL_BRIDGE_UNAVAILABLE": "微信桥接组件不可用",
    "WECHAT_NOT_RUNNING": "没有发现本机正在运行的微信",
    "WECHAT_NOT_LOGGED_IN": "微信未登录或无法读取本地数据库",
    "WECHAT_VERSION_UNSUPPORTED": "当前微信版本不在已验证范围内",
    "WECHAT_ACCOUNT_SELECTION_REQUIRED": "请明确选择一个微信账号",
    "WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE": "无法稳定读取当前微信账号身份",
    "WECHAT_SESSION_NOT_RESOLVED": "会话无法解析，请重新读取会话列表后选择",
    "ALLOWLIST_REQUIRED": "请至少选择一个允许回复的联系人或群",
    "PRIMARY_USER_REQUIRED": "请指定「这就是我」的主用户",
    "PRIMARY_USER_SCOPE_INVALID": "主用户必须是白名单里的私聊",
    "RISK_ACK_REQUIRED": "请先阅读并确认风险说明",
    "WECHAT_FIRST_MESSAGE_TIMEOUT": "10 分钟内没有收到白名单里的消息，可以重试",
    "WECHAT_PROBE_TIMEOUT": "测试发送未在时限内确认",
    "WECHAT_SEND_UNCONFIRMED": "发送后本地数据库未确认，已停止后续发送",
    "WECHAT_SEND_FAILED": "回复没有发出，可以再试",
    "REPLY_RETRY_NOT_FOUND": "这条回复已经不能重试",
    "REPLY_RETRY_LIMIT_REACHED": "这条回复已重试 3 次",
    "DATA_IMPORT_INVALID": "导入的源目录、格式、预览或确认无效",
    "DATA_IMPORT_CONFLICT": "目标里已有内容不同的同一条记录，导入已全部回滚",
    "DATA_IMPORT_IN_PROGRESS": "已有导入或生命周期任务在进行",
    "CHANNEL_START_FAILED": "微信渠道启动失败，已回到本地模式",
    "CHANNEL_CAPABILITY_DEGRADED": "微信渠道当前不能可靠收发消息",
    "EVENT_CURSOR_EXPIRED": "事件游标已过期，请重新读取当前状态",
    "WORLD_NOT_CONFIGURED": "该角色尚未配置世界模型",
    "SCHEDULE_DAY_NOT_CURRENT": "只能重新生成当前这一天的日程",
    "SCHEDULE_VERSION_CONFLICT": "日程已经变化，请刷新后再试",
    "SCHEDULE_GENERATION_IN_PROGRESS": "这个角色正在生成日程，请稍后再试",
    "SCHEDULE_REGENERATE_LIMIT_REACHED": "今天的重新生成次数已用完",
    "SCHEDULE_OPERATION_CONFLICT": "同一操作ID被用于不同请求",
    "SCHEDULE_OUTPUT_INVALID": "模型给出的日程不符合世界设定，原日程未改变",
    "SCHEDULE_COMMITMENT_CONFLICT": "模型给出的日程没有安排已确认的约定，原日程未改变",
    "SCHEDULE_WRITE_FAILED": "日程写入失败，原日程未改变",
    "WORLD_DAY_KEY_MISMATCH": "请求日期与当前逻辑日不一致",
    "BONDING_NOT_AVAILABLE": "暂无可信的羁绊数据",
    "FACT_CONTEXT_TOO_LARGE": "事实内容超过印象生成上限",
    "BAD_GATEWAY": "上游服务请求失败",
    "COGNITION_DATA_INVALID": "认知数据无效",
    "CONSTELLATION_DATA_INVALID": "记忆星图数据无效",
    "CROSS_ROLE_ACCESS_DENIED": "无法访问其他角色的数据",
    "RESTART_FAILED": "Core 重启失败",
    "CORE_RELOAD_UNAVAILABLE": "Core 当前不支持重启",
    "GATEWAY_TIMEOUT": "上游服务响应超时",
    "INCOMPLETE_TRACE": "记忆来源链路不完整",
    "INVALID_INPUT": "请求参数无效",
    "MODEL_NOT_SELECTED": "请先为供应商选择模型",
    "API_KEY_REQUIRED": "请填写该供应商地址的 API 密钥",
    "ROLE_RECOVERY_REQUIRED": "发现未登记角色目录，请先显式恢复草稿或删除",
    "ROLE_RECOVERY_UNSAFE": "角色目录含未知文件或不安全路径，请先检查目录",
    "ROLE_FILE_RECOVERY_REQUIRED": "角色文件操作尚未恢复，请解除文件占用后重试",
    "PROVIDER_IN_USE": "使用中的供应商不能删除或移除",
    "PROVIDER_NOT_FOUND": "请求的供应商不存在",
    "JOB_NOT_FOUND": "请求的后台任务不存在",
    "RESTART_IN_PROGRESS": "已有 Core 生命周期任务正在执行",
    "ROLE_ACTIVE": "运行中的角色不能删除",
    "ROLE_DRAFT_CANNOT_ACTIVATE": "草稿角色尚未完成，不能启用",
    "ROLE_DRAFT_CANNOT_EXPORT": "草稿角色尚未完成，不能导出",
    "NO_ACTIVE_PROVIDER": "请先启用已选择模型的供应商",
    "AI_OUTPUT_INVALID": "AI 候选未通过字段校验",
    "ROLE_RETAINED_CANNOT_ACTIVATE": "该角色包已删除，请先恢复角色或清理保留数据",
    "ROLE_PACKAGE_INVALID": "角色包校验失败",
    "ROLE_ID_CONFLICT": "角色 ID 已存在，请选择更新版本或新建角色",
    "ROLE_SWITCH_UNSUPPORTED": "当前渠道不能安全切换角色",
    "ROLE_BUNDLED_CANNOT_DELETE": "应用内置角色包不能删除",
    "ROLE_ID_RESERVED": "该角色 ID 保留给已删除角色的数据，不能分配给其他角色",
    "ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED": "恢复角色数据需要确认 role_id",
    "ROLE_DATA_PURGE_CONFIRMATION_REQUIRED": "永久删除角色数据需要确认 role_id",
    "ROLE_ASSET_INVALID": "角色素材校验失败",
    "PERSONA_EMPTY": "人设文本不能为空",
    "SPEAKING_STYLE_YAML_INVALID": "说话方式 YAML 语法错误",
    "SPEAKING_STYLE_MAPPING_REQUIRED": "说话方式内容必须是 YAML 映射",
    "SPEAKING_STYLE_RULES_REQUIRED": "rules 必须是非空字符串",
    "SPEAKING_STYLE_FIELD_UNKNOWN": "说话方式包含不支持的字段",
    "WORLD_YAML_INVALID": "世界 YAML 语法无效",
    "WORLD_MAPPING_REQUIRED": "世界 YAML 内容必须是映射",
    "WORLD_ROLE_ID_MISMATCH": "世界角色 ID 与当前角色不一致",
    "WORLD_VERSION_REQUIRED": "世界版本字段缺失",
    "WORLD_FIELD_REQUIRED": "世界文件缺少必要字段",
    "WORLD_SCHEDULE_INVALID": "作息字段类型、时区或时段无效",
    "DESCRIPTION_TOO_LONG": "简介不能超过 10000 个字符",
    "WORLD_STRICT_VALIDATION_FAILED": "世界内容未通过严格校验",
    "WORLD_STRICT_VALIDATION_PENDING": "世界内容仍有待确认项",
    "ROLE_SWITCH_FAILED": "新角色启动失败，已恢复原角色",
    "ROLE_SWITCH_ROLLBACK_FAILED": "角色切换失败，原角色也未能恢复",
    "ROLE_SWITCH_DRAIN_TIMEOUT": "原伴侣的对话未能及时结束，切换已取消",
    "ROLE_NOT_FOUND": "请求的角色不存在",
    "ROLE_SCOPE_UNBOUND": "角色与指定范围未绑定",
    "SERVICE_UNAVAILABLE": "服务暂不可用",
    "SCHEDULE_NOTHING_TO_REGENERATE": "今天剩下的时段都已经开始或被占用",
    "GENERATION_PEOPLE_INPUT_REQUIRED": "请先写下身边的人，AI 只帮你整理措辞",
    "CONTACT_AVATAR_NOT_FOUND": "这个联系人没有头像",
    "STICKER_NOT_FOUND": "表情不存在",
    "STICKER_IMPORT_NOT_FOUND": "导入任务不存在或已结束",
    "STICKER_IMPORT_IN_PROGRESS": "这个角色已经有一批表情在导入",
    "STICKER_IMPORT_TOO_MANY": "一次最多导入 50 个文件",
    "STICKER_JOB_BUSY": "这个角色的表情库正在导入或批量处理",
    "STICKER_JOB_NOT_FOUND": "批量任务不存在或已结束",
    "STICKER_TAGGING_UNAVAILABLE": "当前供应商不能看图，无法自动打标签",
    "STICKER_LIBRARY_UNREADABLE": "表情库读不出来",
    "UPSTREAM_INVALID_RESPONSE": "供应商返回了无效响应",
    "UPSTREAM_OUTPUT_TRUNCATED": "模型的回复太长被截断了",
    "UPSTREAM_NOT_FOUND": "供应商接口地址不存在",
    "UPSTREAM_RATE_LIMITED": "供应商请求超过速率限制",
    "UPSTREAM_SERVER_ERROR": "供应商服务暂时不可用",
    "UPSTREAM_TIMEOUT": "供应商响应超时",
    "IMAGE_GENERATION_REJECTED": "生图供应商拒绝了这次内容",
    # N12 sticker drawing (v1.1.4 K19b–K19d)
    "NO_IMAGE_PROVIDER": "还没有使用中的生图供应商",
    "STICKER_STYLE_NOT_READY": "这个角色的表情形象卡还没确认",
    "STICKER_DRAW_BUSY": "这个角色正在画另一张",
    "IMAGE_PROVIDER_EDITS_UNSUPPORTED": "使用中的生图模型不能带参考图",
    "STICKER_DRAW_LIMIT_REACHED": "伴侣现画今天已经到上限",
    # D29 voice v2 upgrade (v1.2.2 K66)
    "ROLE_VOICE_UPGRADE_NOT_ELIGIBLE": "这个角色不能升级说话方式",
    "ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED": "说话方式升级预览已过期或已使用",
    # N13 release build without a role (v1.4 K70b)
    "SETUP_REQUIRED": "还没有启用的角色",
    # D27 surfing (v1.2 K51)
    "VIDEO_INPUT_TEST_RUNNING": "已有视频输入测试正在进行",
    "VIDEO_INPUT_TEST_TOO_SOON": "两次视频输入测试至少间隔一分钟",
    "SURFING_SETTINGS_INVALID": "冲浪设置的取值不对",
    "BILIBILI_LOGIN_IN_PROGRESS": "已经有一个 B 站二维码在等扫码",
    "BILIBILI_LOGIN_NOT_FOUND": "这个 B 站二维码不存在或已经过期",
    "BILIBILI_UNAVAILABLE": "B 站现在用不了",
    "UPSTREAM_UNAUTHORIZED": "供应商鉴权失败",
    "UPSTREAM_UNREACHABLE": "无法连接到供应商",
    "UNAUTHORIZED": "需要有效的 API 密钥",
    # D30 stickers in role packages (K71)
    "ROLE_PACKAGE_STICKERS_TOO_LARGE": "表情太多，放不进角色包",
    "STORAGE_INSUFFICIENT": "磁盘空间不够",
}

SAFE_DETAIL_KEYS = frozenset({
    "chapter_id", "missing_fields", "operation_id", "replayed",
    "valid", "errors", "schema_violations", "warnings", "statistics", "line", "column",
    "path", "message", "severity", "file", "category", "activities_count",
    "festivals_count", "mates_count", "entities_count", "locations_count", "count",
    "reachable", "latency_ms", "upstream_status", "loc", "type",
    "issues", "field", "code", "blocked_channels", "channel_id", "channel_kind", "reason_code",
    "role_id", "existing_version", "current_day_key", "step", "bytes", "max_count", "max_bytes",
    "slot", "commitment_id", "plan_revision",
    "client_version", "bridge_revision", "retryable", "table",
    "reason", "finish_reason", "detail",
    # D27 (K50): when the Bilibili source can take a login again (ISO time).
    "retry_at",
    # N12 image provider test: which of the three checks passed (booleans only).
    "generations_ok", "edits_ok", "transparent",
})
SAFE_VALIDATION_FIELDS = frozenset({
    "body", "query", "path", "header", "role_id", "scope_id", "scope_ids", "keyword",
    "layer", "entity_ids", "created_after", "created_before", "importance_min", "importance_max",
    "confidence_min", "confidence_max", "lifecycle", "limit", "offset", "id", "name",
    "type", "file", "endpoint", "apiKey", "apiKeyConfigured", "enabled", "description", "baseUrl",
    "timeout", "retryAttempts", "logLevel", "enableCache", "cacheTTL", "enableMetrics",
    "autoBackup", "api", "providers", "advanced", "title", "content", "tags",
    "selected_model", "role_name", "brief_description", "target_field", "required",
    "relatedMemories", "createdAt", "updatedAt", "email", "phone", "relatedRoles",
    "traits", "skills", "characteristics", "relatedContacts", "checks", "page", "text",
    "pageSize", "search", "sortBy", "sortOrder", "q", "format", "version", "tier",
    "before", "include_dormant", "entity_id", "occurred_after", "occurred_before",
    "source", "level", "from", "to", "after_id", "before_id", "Last-Event-ID", "mode",
    "day_key", "subject_entity_id", "retention", "existing_text", "instruction", "stream", "author",
})
SAFE_VALIDATION_MESSAGES = frozenset({
    # D30 (K71) stickers/ in a role package
    "表情文件损坏",
    "只有 .sor 角色包可以带表情包",
    "表情包里有重复的路径",
    "表情包里有加密的文件",
    "表情包里有链接",
    "表情包里不能有子目录",
    "表情包里有不支持的文件",
    "表情包缺少 library.json",
    "library.json 无效",
    "表情记录与文件对不上",
    "表情记录重复",
    "表情包里有没登记的图片",
    "表情文件与记录不一致",
    "候选内容不符合该步骤的字段要求，请修改或重新生成",
    "名称规范化后重复，请改成不同的名字",
    "引用了尚未采纳的地点、时段、季节、天气或活动",
    "活动文案写了一整天，但占用的时段不满一天",
    "候选里出现了你没有提供的人物",
    "候选里出现了你没有提供的人物、关系或特点",
    "上游步骤已重新采纳，请重新生成或确认保持原样",
    "组装后的角色包未通过校验或真实加载",
    "这一章由角色生成链管理，请回到生成链对应步骤修改",
    "请先写下她是谁",
    "请上传一张有效头像",
    "转换内容缺少已保存笔记的来源",
    "转换内容与已保存笔记的来源不一致",
    "请补充明确的时段或时刻",
    "请使用有效的公历日期或 00:00–23:59 时刻",
    "这个时段跨越角色现有安排，请提供具体时刻",
    "请先提供角色自己的假期日期",
    "暂不支持农历换算，请提供明确公历日期",
    "活动或人物引用了未定义的地点，请补充她生活的地方",
    "设定引用了未定义的人物，请补充身边的人",
    "无法无损定位原设定片段，请使用高级编辑器修改",
    "角色设定未通过整包校验，请检查高级设定",

    "发现未登记角色目录，请先显式恢复草稿或删除",
    "WeChatVoiceState class is required",
    "WeChatVoicePromptComposer.build method is required",
    "SHIROHA_VOICE_VERSION must match bundled ROLE_VERSION",
    "SHIROHA_VOICE_FINAL must be a non-empty literal string",
    "Invalid YAML syntax",
    "YAML document must be a mapping",
    "role_id must be shiroha",
    "world_version is required",
    "activities is required",
    "festivals is required",
    "mates is required",
    "活动引用了未定义的地点",
    "该渠道不能在切换期间暂存或补拉入站消息",
    "角色包路径无效",
    "角色包文件缺失",
    "旧角色包校验失败，请重新导入有效包",
    "角色清单文件缺失",
    "角色清单格式无效",
    "角色 ID 与目录不一致",
    "角色包缺少必要文件",
    "角色包 YAML 文件无效",
    "角色世界严格校验失败",
    "角色人设内容不能为空",
    "角色人设文件校验失败",
    "角色包格式无效",
    "旧 ZIP 缺少展示字段，已使用角色 ID 和版本号填充",
    "人设文本不能为空",
    "说话方式 YAML 语法错误",
    "说话方式内容必须是 YAML 映射",
    "rules 必须是非空字符串",
    "说话方式包含不支持的字段",
    "素材上传字段无效",
    "素材类型无效",
    "素材图片文件无效",
    "世界 YAML 语法无效",
    "世界 YAML 内容必须是映射",
    "世界角色 ID 与当前角色不一致",
    "世界版本字段缺失",
    "世界文件缺少必要字段",
    "作息字段类型、时区或时段无效",
    "简介不能超过 10000 个字符",
    "角色素材校验失败",
    "世界内容未通过严格校验",
    "世界内容仍有待确认项",
})
SAFE_ERROR_PATHS = frozenset({
    "$", "$.role_id", "$.world_version", "$.activities", "$.festivals", "$.mates",
    "notebook.json", "__init__.py", "wechat_persona_prompt.py", "manifest.json",
    "persona/prompt.txt", "persona/rules.yaml", "persona/voice.yaml",
    "world/world.yaml", "world/activities.yaml", "world/festivals.yaml",
    "world/culture_festival.yaml", "world/mates.yaml",
    "world/schedule.yaml", "world/places.yaml",
    "assets/avatar.png", "assets/illustration.png", "assets/avatar.jpg", "assets/avatar.webp",
    "assets/illustration.jpg", "assets/illustration.webp",
})
SAFE_ERROR_FILES = frozenset({
    "manifest.json", "world/schedule.yaml", "world/places.yaml", "assets/avatar.png", "assets/illustration.png",
    "world", "activities", "festivals", "culture_festival", "mates", "persona",
    "persona/prompt.txt", "persona/rules.yaml", "world/world.yaml", "world/activities.yaml",
    "world/festivals.yaml", "world/culture_festival.yaml", "world/mates.yaml",
    "persona/voice.yaml", "notebook.json",
})
SAFE_VALIDATION_TYPES = frozenset({
    "date_from_datetime_parsing", "datetime_parsing", "enum", "extra_forbidden",
    "finite_number", "float_parsing", "greater_than_equal", "int_parsing", "json_invalid",
    "less_than_equal", "literal_error", "missing", "model_attributes_type", "model_type",
    "string_pattern_mismatch", "string_too_long", "string_too_short", "string_type",
    "too_short", "url_parsing", "value_error",
})
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_SAFE_FIELD_PATH = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]{1,4}|[A-Za-z_][A-Za-z0-9_]*)\])?"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]{1,4}|[A-Za-z_][A-Za-z0-9_]*)\])?)*$"
)
_SAFE_CHANNEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_CHANNEL_KIND = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# D30: entries of a package's stickers/ directory (content-addressed names, no user text).
_STICKER_PACKAGE_PATH = re.compile(r"stickers(?:/library\.json|/s-[0-9a-f]{12}\.(?:gif|png|jpg|webp))?")
_SAFE_ROLE_ID = re.compile(r"^[a-z0-9_-]{1,64}$")
_SAFE_VERSION = re.compile(r"^[0-9]{1,4}(?:\.[0-9]{1,4}){0,3}(?:[-+][0-9A-Za-z.-]{1,32})?$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OMIT = object()
_SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
KNOWN_ERROR_CODES = frozenset(
    {code for code, _message in HTTP_ERROR_DEFAULTS.values()}
    | set(DOMAIN_ERROR_MESSAGES)
    | {"HTTP_ERROR"}
)


def _timestamp() -> str:
    return datetime.now(_SHANGHAI_TZ).isoformat(timespec="seconds")


def request_id_for(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    if not request_id:
        supplied_id = request.headers.get("X-Request-ID", "").strip()
        request_id = supplied_id if _REQUEST_ID.fullmatch(supplied_id) else str(uuid4())
        request.state.request_id = request_id
    return request_id


def normalize_error_details(
    value: Any,
    *,
    depth: int = 0,
    budget: list[int] | None = None,
    parent_key: str | None = None,
) -> Any:
    if budget is None:
        budget = [0]
    budget[0] += 1
    if depth > 4 or budget[0] > 512:
        return _OMIT
    if parent_key == "current_day_key":
        if not isinstance(value, str):
            return _OMIT
        try:
            return value if date.fromisoformat(value).isoformat() == value else _OMIT
        except ValueError:
            return _OMIT
    if isinstance(value, dict):
        result = {}
        preferred_keys = ("valid", "path", "file", "line", "column", "severity",
                          "statistics", "reachable", "latency_ms")
        ordered_items = sorted(value.items(), key=lambda item: (
            item[0] not in preferred_keys, item[0] in {"errors", "schema_violations", "warnings"}
        ))
        for index, (key, item) in enumerate(ordered_items):
            if index >= 50:
                break
            if key not in SAFE_DETAIL_KEYS:
                continue
            normalized = normalize_error_details(item, depth=depth + 1, budget=budget,
                                                 parent_key=key)
            if normalized is not _OMIT:
                result[key] = normalized
        return result
    if isinstance(value, (list, tuple)):
        result = []
        for item in value[:50]:
            normalized = normalize_error_details(item, depth=depth + 1, budget=budget,
                                                 parent_key=parent_key)
            if normalized is not _OMIT:
                result.append(normalized)
        return result
    if parent_key in {"valid", "reachable", "retryable", "generations_ok", "edits_ok", "transparent"}:
        return value if type(value) is bool else _OMIT
    if parent_key in {"line", "column"} and value is None:
        return None
    if parent_key in {
        "line", "column", "activities_count", "festivals_count", "mates_count",
        "entities_count", "locations_count", "count", "upstream_status", "bytes", "max_count", "max_bytes",
    }:
        return value if type(value) is int else _OMIT
    if parent_key == "latency_ms":
        return value if value is None or (type(value) in {int, float} and math.isfinite(value)) else _OMIT
    if isinstance(value, str):
        if parent_key == "chapter_id":
            return value if value in {"identity","personality_history","speaking_style","home_world","customs_festivals","daily_life","relationships"} else _OMIT
        if parent_key == "missing_fields":
            return value if value in {"identity","avatar","home_world.places","daily_life.time"} else _OMIT
        if parent_key == "step":
            return value if value in {"appearance", "personality", "history", "speaking_style", "tone", "places",
                                      "rhythm", "festivals", "people", "assembly",
                                      "prepare", "discover", "account", "allowlist", "primary_user",
                                      "risk_ack", "activate", "first_message"} else _OMIT
        if parent_key == "client_version":
            return value if re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}", value) else _OMIT
        if parent_key == "bridge_revision":
            return value if re.fullmatch(r"[0-9a-f]{40}", value) else _OMIT
        if parent_key == "operation_id":
            return value if re.fullmatch(r"[0-9a-fA-F-]{36}", value) else _OMIT
        if parent_key == "reason":
            # K6/D8: fixed lower-case reason codes only, never upstream text.
            return value if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", value) else _OMIT
        if parent_key == "finish_reason":
            return value if re.fullmatch(r"[A-Za-z0-9_.:-]{1,32}", value) else _OMIT
        if parent_key in {"code", "reason_code"}:
            return value if _ERROR_CODE.fullmatch(value) else _OMIT
        if parent_key == "detail":
            return value if value == "先在「她在看什么」页做一次视频输入测试" else _OMIT
        if parent_key == "retry_at":
            return value if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value) else _OMIT
        if parent_key == "field":
            return value if value in {"Last-Event-ID", "$"} or (len(value) <= 256 and _SAFE_FIELD_PATH.fullmatch(value)) else _OMIT
        if parent_key == "slot":
            return value if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) else _OMIT
        if parent_key == "commitment_id":
            return value if _SAFE_CHANNEL_ID.fullmatch(value) else _OMIT
        if parent_key == "channel_id":
            return value if _SAFE_CHANNEL_ID.fullmatch(value) else _OMIT
        if parent_key == "channel_kind":
            return value if _SAFE_CHANNEL_KIND.fullmatch(value) else _OMIT
        if parent_key == "role_id":
            return value if _SAFE_ROLE_ID.fullmatch(value) else _OMIT
        if parent_key == "existing_version":
            return value if _SAFE_VERSION.fullmatch(value) else _OMIT
        if parent_key == "loc":
            return value if value in SAFE_VALIDATION_FIELDS or value in {
                "body", "query", "path", "header", "field"
            } else "field"
        if parent_key == "message" and value not in SAFE_VALIDATION_MESSAGES:
            return "校验未通过"
        if parent_key in {"errors", "schema_violations", "warnings"} and value not in SAFE_VALIDATION_MESSAGES:
            return "校验未通过"
        if parent_key == "path" and value not in SAFE_ERROR_PATHS and not _STICKER_PACKAGE_PATH.fullmatch(value):
            return _OMIT
        if parent_key == "file" and value not in SAFE_ERROR_FILES:
            return _OMIT
        if parent_key == "type":
            return value if value in SAFE_VALIDATION_TYPES else _OMIT
        if parent_key == "category":
            return value if value in {"validation", "pending"} else _OMIT
        if parent_key == "severity":
            return value if value in {"error", "warning"} else _OMIT
        if parent_key in {"message", "errors", "schema_violations", "warnings", "path", "file"}:
            return value
        return _OMIT
    if type(value) is float and not math.isfinite(value):
        return _OMIT
    if value is None or type(value) in {bool, int, float}:
        return value
    return _OMIT


def error_response(
    request: Request,
    status_code: int,
    *,
    code: str | None = None,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    default_code, default_message = HTTP_ERROR_DEFAULTS.get(
        status_code, ("HTTP_ERROR", "请求无法完成")
    )
    resolved_code = (code if isinstance(code, str) and _ERROR_CODE.fullmatch(code)
                     and code in KNOWN_ERROR_CODES else default_code)
    message = DOMAIN_ERROR_MESSAGES.get(resolved_code, default_message)
    error: dict[str, Any] = {"code": resolved_code, "message": message}
    safe_details = normalize_error_details(details)
    if details is not None and safe_details is not _OMIT and safe_details not in ({}, []):
        error["details"] = jsonable_encoder(safe_details)
    request_id = request_id_for(request)
    response = JSONResponse(
        status_code=status_code,
        headers=headers,
        content={"success": False, "error": error,
                 "meta": {"timestamp": _timestamp(), "request_id": request_id}},
    )
    response.headers["X-Request-ID"] = request_id
    return response
