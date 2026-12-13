/**
 * 错误码 → 中文文案 / 处理建议。文案只按 error.code 选择，状态码只用于兜底未登记的通用码。
 * 码表来源：docs/API-ERROR-CONTRACT.md（已交付）与 docs/BACKEND-REWORK-2026-11-07.md（目标契约，R2/R3/R11/N1/N2）。
 * 后端新增 code 时在这里登记；未登记的 code 不猜原因，落回状态码文案。
 */

export interface ErrorCopy {
  message: string
  hint?: string
}

export const ERROR_CODE_COPY: Record<string, ErrorCopy> = {
  // 上下文与隔离
  ROLE_NOT_FOUND: { message: '角色不存在，请检查角色配置。' },
  SETUP_REQUIRED: { message: '还没有启用的角色。', hint: '先导入或新建一个角色。' },
  ROLE_SCOPE_UNBOUND: { message: '这个角色还没有登记数据，请在顶栏「当前伴侣」里重新选择角色。' },
  CROSS_ROLE_ACCESS_DENIED: { message: '不允许跨角色访问数据。' },
  CONTEXT_NOT_FOUND: { message: '角色不存在。' },
  CONTEXT_MISMATCH: { message: '角色与请求的数据对不上，请重新选择角色。' },
  INVALID_CONTEXT_FORMAT: { message: '角色编号格式无效。' },
  INCOMPLETE_TRACE: { message: '溯源不完整：没有可达且获授权的原始事件。' },
  INVALID_INPUT: { message: '请求参数无效，请检查角色、时间范围和筛选值。' },
  INVALID_LANGUAGE: { message: '语言参数无效，仅支持 zh 或 en。' },

  // 角色与世界
  WORLD_NOT_CONFIGURED: { message: '这个角色还没有自己的小世界。' },
  WORLD_DAY_KEY_MISMATCH: { message: '角色世界已经过了一天，请刷新。' },
  FACT_CONTEXT_TOO_LARGE: { message: '事实内容过长，无法生成印象。' },
  ROLE_ACTIVE: { message: '这个角色正在运行，不能删除。', hint: '先切换到其他伴侣再删除。' },
  // 角色注册表与切换伴侣（N2 契约 §7 错误码表）
  RESTART_IN_PROGRESS: { message: '已经有一个重启或切换任务在进行。', hint: '等它结束后再试。' },
  ROLE_DRAFT_CANNOT_ACTIVATE: { message: '草稿角色还没有完成，不能启用。', hint: '先在新建向导里完成它。' },
  ROLE_RETAINED_CANNOT_ACTIVATE: { message: '这个角色的角色包已经删除，不能启用。', hint: '重新导入原角色包并选择恢复数据。' },
  ROLE_PACKAGE_INVALID: { message: '角色包校验没有通过。', hint: '按下面列出的问题修改后再试。' },
  ROLE_SWITCH_UNSUPPORTED: { message: '当前有消息渠道不能在切换期间暂存消息，暂时不能切换伴侣。', hint: '下面列出了是哪些渠道。' },
  ROLE_BUNDLED_CANNOT_DELETE: { message: '应用自带的角色不能删除。' },
  ROLE_ID_RESERVED: { message: '这个角色 ID 留给了一个已删除角色的数据。', hint: '如果这是原来那个角色的包，导入时选择「恢复保留的数据」。' },
  ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED: { message: '恢复数据需要输入角色 ID 确认，输入的不一致。' },
  ROLE_DATA_PURGE_CONFIRMATION_REQUIRED: { message: '永久删除数据需要输入角色 ID 确认，输入的不一致。' },
  ROLE_SWITCH_FAILED: { message: '新伴侣没能启动，已经恢复原来的伴侣。' },
  ROLE_SWITCH_ROLLBACK_FAILED: { message: '切换失败，原来的伴侣也没能恢复。', hint: '到诊断页查看健康状态和日志。' },
  ROLE_SWITCH_DRAIN_TIMEOUT: { message: '原来的伴侣还有对话没结束，切换已取消。', hint: '稍后再试。' },
  JOB_NOT_FOUND: { message: '找不到这个后台任务，可能已经过期。' },
  // 角色工作室与新建向导（docs/ROLE-STUDIO-API-CONTRACT.md）
  ROLE_ID_CONFLICT: { message: '这个角色 ID 已经被占用。', hint: '换一个 ID。' },
  ROLE_DRAFT_CANNOT_EXPORT: { message: '草稿角色还没有完成，不能导出。' },
  AI_STREAM_INTERRUPTED: { message: '生成中断了，没有收到完整的结果。', hint: '可以重新生成。' },
  // 角色笔记本（docs/V1-B4-ROLE-NOTEBOOK-CONTRACT.md §6）
  NOTEBOOK_VERSION_CONFLICT: { message: '笔记已经在别的窗口改过了。', hint: '你的修改还在这里；重新读取后再合并。' },
  NOTEBOOK_SOURCE_CHANGED: { message: '高级设定被改过，和笔记对不上了。', hint: '先让 AI 从现有设定重新整理并确认，或继续用高级编辑。' },
  // K66 升级说话方式（v1.2.2 D29 §5）
  ROLE_VOICE_UPGRADE_NOT_ELIGIBLE: { message: '这个角色不需要或不能升级说话方式。', hint: '已经是第 2 版、内置角色、或者角色文件读不出来时都不能升级。' },
  ROLE_VOICE_UPGRADE_PREVIEW_EXPIRED: { message: '这次预览已经过期或用过了。', hint: '预览 10 分钟内有效，重新生成一次预览再保存。' },
  NOTEBOOK_APPLY_IN_PROGRESS: { message: '这个角色已经有一个应用任务在进行。', hint: '等它结束后再试。' },
  NOTEBOOK_OPERATION_CONFLICT: { message: '这次应用和之前的请求对不上。', hint: '重新读取笔记后再应用一次。' },
  NOTEBOOK_APPLY_INTERRUPTED: { message: '应用被中断了，角色设定没有改动。', hint: '可以再应用一次。' },
  NOTEBOOK_OPERATION_EXPIRED: { message: '这次应用的结果已经过期。', hint: '重新读取笔记，确认后再应用。' },
  NOTEBOOK_OPERATION_STATE_DIVERGED: { message: '应用记录和角色文件的状态不一致。', hint: '重新读取笔记，确认后再应用。' },
  NOTEBOOK_CANDIDATE_USED: { message: '这份整理结果已经采纳过了。' },
  NOTEBOOK_CANDIDATE_EXPIRED: { message: '整理结果已经失效。', hint: '重新让 AI 整理一次。' },
  NOTEBOOK_INVALID: { message: '笔记的内容或格式不对。', hint: '每章最多 20,000 字，合计最多 100,000 字。' },
  NOTEBOOK_VERSION_UNSUPPORTED: { message: '这份笔记的版本太新，当前版本读不了。' },
  ROLE_PACKAGE_VERSION_UNSUPPORTED: { message: '这个角色包的版本太新，当前版本读不了。' },
  NOTEBOOK_VALIDATION_FAILED: { message: '角色设定还缺少必要内容。', hint: '按章节旁的提示补齐后再应用。' },
  // 角色生成链（docs/B5-ROLE-GENERATION-CONTRACT.md §10）
  GENERATION_SESSION_NOT_FOUND: { message: '这个角色还没有开始生成，或者已经放弃了。' },
  GENERATION_SESSION_EXISTS: { message: '这个角色已经有一个生成过程。', hint: '重新读取后接着做。' },
  GENERATION_ROLE_NOT_ELIGIBLE: { message: '这个角色不能用生成链。', hint: '内置或旧格式角色请在角色工坊里编辑。' },
  GENERATION_STEP_NOT_READY: { message: '前面的步骤还没有采纳。', hint: '先采纳它依赖的步骤。' },
  GENERATION_INPUT_CONFLICT: { message: '前面的步骤刚改过，这份候选基于旧内容。', hint: '重新读取后再抽一次。' },
  GENERATION_REVISION_CONFLICT: { message: '这一步已经在别的窗口改过了。', hint: '重新读取后再采纳。' },
  GENERATION_OPERATION_CONFLICT: { message: '这次操作和之前的请求对不上。', hint: '重新读取后再试。' },
  GENERATION_BUSY: { message: '这个角色正在生成或保存。', hint: '等它结束后再试。' },
  GENERATION_STEP_STALE: { message: '有步骤需要复核。', hint: '对标「需复核」的步骤重新生成，或确认保持原样。' },
  GENERATION_INTERRUPTED: { message: '保存被中断了，角色没有改动。', hint: '可以再保存一次。' },
  GENERATION_CANDIDATE_EXPIRED: { message: '候选已经过期（超过 30 分钟或服务重启过）。', hint: '再抽一次。' },
  GENERATION_CANDIDATE_INVALID: { message: '内容不符合这一步的要求。', hint: '按提示修改，或重新生成。' },
  GENERATION_PERSON_INVENTED: { message: 'AI 润色时加了你没写过的人物、关系或特点，这次没有采用。', hint: '编辑区没有变。可以再润色一次，或者直接采纳你写的。' },
  // D25 联系人头像（v1.1.9 K38）：没有头像不算错误，界面退回首字色块
  CONTACT_AVATAR_NOT_FOUND: { message: '这个联系人没有头像。' },
  // N11 表情库（v1.1.3 K17）
  STICKER_NOT_FOUND: { message: '这张表情已经不在库里了。', hint: '刷新表情墙。' },
  STICKER_IMPORT_NOT_FOUND: { message: '找不到这次导入任务，可能服务重启过。', hint: '已经入库的表情不受影响，刷新表情墙看看，缺的再导入一次。' },
  STICKER_IMPORT_IN_PROGRESS: { message: '这个伴侣还有一批表情在导入。', hint: '等那一批结束，或者先停止它。' },
  STICKER_IMPORT_TOO_MANY: { message: '一次最多导入 50 个文件。', hint: '分成几批再导入。' },
  // K46 表情批量操作（v1.2）
  STICKER_JOB_BUSY: { message: '这个伴侣的表情库正在导入或批量处理。', hint: '等当前任务结束，或者先停止它。' },
  ROLE_PACKAGE_STICKERS_TOO_LARGE: { message: '表情太多，放不进角色包。', hint: '可以不勾「包含表情包」导出，或者先删掉一些表情。' },
  STORAGE_INSUFFICIENT: { message: '磁盘空间不够。', hint: '清理一些空间后再试。' },
  STICKER_JOB_NOT_FOUND: { message: '找不到这次批量任务，可能服务重启过。', hint: '已经打好的标签已保存，刷新表情墙看看。' },
  STICKER_TAGGING_UNAVAILABLE: { message: '使用中的供应商不能看图，没法自动打标签。', hint: '手动选情绪和场景，或者换一个能看图的供应商。' },
  STICKER_LIBRARY_UNREADABLE: { message: '这个伴侣的表情库文件读不出来。', hint: '文件没有被改动。到「诊断与日志」导出诊断包，或者联系开发者。' },
  // D27 冲浪与 B 站（v1.2 K49–K51）
  SURFING_SETTINGS_INVALID: { message: '冲浪设置里有一项不合规，没有保存。', hint: '检查每天的数量和关注的 UP 主，改好再保存。' },
  // D28 看视频（v1.3 K59 / G39）
  VIDEO_INPUT_TEST_RUNNING: { message: '已经有一次视频输入测试在进行。', hint: '等它测完（最长 1 分钟）再看结果。' },
  VIDEO_INPUT_TEST_TOO_SOON: { message: '两次视频输入测试至少隔一分钟。', hint: '稍后再测。' },
  BILIBILI_LOGIN_IN_PROGRESS: { message: '已经有一个二维码在等扫码。', hint: '扫那一个，或者等它过期（3 分钟）再重新生成。' },
  BILIBILI_LOGIN_NOT_FOUND: { message: '这个二维码已经过期了。', hint: '重新生成一个再扫。' },
  BILIBILI_UNAVAILABLE: { message: '现在没法向 B 站要二维码。', hint: '过一会儿再试。' },
  // N12 画表情包（v1.1.4）
  NO_IMAGE_PROVIDER: { message: '还没有使用中的生图供应商。', hint: '到供应商中心新建一个「生图」供应商，测试通过后设为使用中。' },
  STICKER_STYLE_NOT_READY: { message: '这个角色的表情形象卡还没确认。', hint: '先在上面的形象卡里上传参考图并确认。' },
  STICKER_DRAW_BUSY: { message: '这个角色正在画另一张。', hint: '等它画完再试。' },
  IMAGE_PROVIDER_EDITS_UNSUPPORTED: { message: '使用中的生图模型不能带参考图，画不出同一个角色。', hint: '换一个能带参考图（images/edits）的生图供应商。' },
  STICKER_DRAW_LIMIT_REACHED: { message: '伴侣现画今天已经到上限了。', hint: '明天会重新计数，也可以在伴侣现画里调高上限。' },
  IMAGE_GENERATION_REJECTED: { message: '生图供应商拒绝了这次请求（内容审核）。', hint: '换个情绪或配字再试。' },
  GENERATION_PEOPLE_INPUT_REQUIRED: { message: '先写下身边的人，AI 只帮你整理措辞。', hint: '在左边添加至少一个人，再点「AI 润色」。' },
  // 生成链（B5）与模型日程（N9）共用：生成链里改文案或时段，日程里重新生成即可
  ACTIVITY_TEXT_SLOT_MISMATCH: { message: '有活动写了「一整天」，但只占了几个时段。', hint: '改文案或占用的时段；日程里可以再生成一次。' },
  GENERATION_IMAGE_UNSUPPORTED: { message: '这个供应商不能看图。', hint: '换一个支持图片的模型，或者用文字描述。' },
  GENERATION_ASSEMBLY_INVALID: { message: '组装后的角色没有通过校验。', hint: '按下面列出的问题回到对应步骤修改。' },
  COGNITION_DATA_INVALID:{ message: '认知数据无法读取或校验未通过。', hint: '到诊断页导出日志后反馈。' },
  // 模型日程（docs/N9-MODEL-SCHEDULE-CONTRACT.md §12）
  SCHEDULE_DAY_NOT_CURRENT: { message: '已经过了日界，今天的日程换成了新的一天。', hint: '刷新后再试。' },
  SCHEDULE_VERSION_CONFLICT: { message: '日程刚刚变过（约定或世界设定有更新）。', hint: '刷新后再试。' },
  SCHEDULE_GENERATION_IN_PROGRESS: { message: '日程正在生成中。', hint: '等它结束后再试。' },
  SCHEDULE_REGENERATE_LIMIT_REACHED: { message: '今天重新生成的次数已经用完了（每天 3 次）。' },
  SCHEDULE_NOTHING_TO_REGENERATE: { message: '今天剩下的时段都已经开始或被占用。', hint: '这次没有调用模型，也没有占用次数。' },
  SCHEDULE_OPERATION_CONFLICT: { message: '这次重新生成和之前的请求对不上。', hint: '刷新后再试。' },
  SCHEDULE_OUTPUT_INVALID: { message: '模型给出的日程没通过校验，原来的日程没有改动。', hint: '可以再试一次。' },
  SCHEDULE_COMMITMENT_CONFLICT: { message: '模型给出的日程和约定冲突，原来的日程没有改动。', hint: '可以再试一次。' },
  SCHEDULE_WRITE_FAILED: { message: '日程写入失败，原来的日程没有改动。', hint: '反复出现时到诊断页导出日志。' },
  // ACTIVITY_TEXT_SLOT_MISMATCH、COGNITION_DATA_INVALID 已在上面登记（生成链与日程共用）
  // 微信渠道与事件流（docs/N8-WECHATAUTO-CONTRACT.md §9，第三稿）
  CHANNEL_BRIDGE_UNAVAILABLE: { message: '微信桥接组件不可用。', hint: '重新安装或到诊断页导出日志后反馈。' },
  WECHAT_NOT_RUNNING: { message: '没有找到正在运行的微信。', hint: '在这台电脑上打开微信并登录，然后重新检测。' },
  WECHAT_NOT_LOGGED_IN: { message: '微信还没有登录。', hint: '在这台电脑上扫码登录微信，然后重新检测。' },
  WECHAT_VERSION_UNSUPPORTED: { message: '这个微信版本还没有验证过。', hint: '需要 Windows 微信 4.x；换成支持的版本后重新检测。' },
  WECHAT_ACCOUNT_SELECTION_REQUIRED: { message: '需要你选一个微信账号。', hint: '重新检测后从列表里选。' },
  // K36：启动、发送前、每 10 秒都比对电脑上登录的微信和选定的账号
  WECHAT_ACCOUNT_MISMATCH: { message: '电脑上登录的微信不是选定的账号，渠道已停下。', hint: '在电脑上换回选定的微信账号后会自动继续；以后要用现在这个号就改选账号。' },
  WECHAT_ACCOUNT_IDENTITY_UNAVAILABLE: { message: '读不到当前微信账号的身份。', hint: '确认电脑上的微信已打开并登录；读到账号后渠道会自动继续。' },
  WECHAT_SESSION_NOT_RESOLVED: { message: '有勾选的会话没能识别。', hint: '重新读取会话列表后再选。' },
  ALLOWLIST_REQUIRED: { message: '至少选一个联系人或群。' },
  PRIMARY_USER_REQUIRED: { message: '还没有指定「这就是我」。', hint: '选一个联系人，或者点「稍后再说」。' },
  PRIMARY_USER_SCOPE_INVALID: { message: '只能从已勾选的联系人里选，群不能当主用户。' },
  RISK_ACK_REQUIRED: { message: '启用前需要确认账号风险说明。', hint: '换了微信账号或说明更新后，需要再确认一次。' },
  WECHAT_FIRST_MESSAGE_TIMEOUT: { message: '10 分钟内没有收到消息。', hint: '确认发消息的会话已勾选，再等一次。' },
  WECHAT_PROBE_TIMEOUT: { message: '测试消息没有在时限内确认。' },
  WECHAT_SEND_UNCONFIRMED: { message: '回复发出后没能确认，可能已经发出。', hint: '为避免重复，已停止后续发送；检查微信后重启渠道。' },
  WECHAT_SEND_FAILED: { message: '回复没有发出去。', hint: '可以再重试，每条最多 3 次。' },
  REPLY_RETRY_NOT_FOUND: { message: '这条回复已经不能重试了。', hint: '可能已经重试成功、被后来的回复取代，或者渠道重启过。' },
  REPLY_RETRY_LIMIT_REACHED: { message: '这条回复已经重试了 3 次。' },
  CHANNEL_START_FAILED: { message: '微信渠道没能启动，已回到本地模式。', hint: '到运行日志看原因后再试。' },
  CHANNEL_CAPABILITY_DEGRADED: { message: '微信渠道现在不能可靠地收发。', hint: '检查微信窗口和登录状态后重启渠道。' },
  EVENT_CURSOR_EXPIRED: { message: '实时更新断开太久，已重新读取当前状态。' },
  // 一次性导入已有数据（N8 §7）
  DATA_IMPORT_INVALID: { message: '这一步没有通过导入检查。', hint: '按下面的原因处理后再试。' },
  DATA_IMPORT_CONFLICT: { message: '目标里已有内容不同的同一条记录，导入已全部回滚。', hint: '先处理冲突，或换一个角色导入。' },
  DATA_IMPORT_IN_PROGRESS: { message: '已有导入，或重启、切换伴侣的任务在进行。', hint: '等它结束后再试。' },
  DIALOG_UNAVAILABLE: { message: '没能打开选择文件夹的对话框。', hint: '直接把文件夹地址粘贴到输入框里。' },
  CONSTELLATION_DATA_INVALID: { message: '星图数据无法读取或校验未通过。', hint: '到诊断页导出日志后反馈。' },

  // 供应商与模型
  PROVIDER_UNAVAILABLE: { message: '模型服务暂不可用，请稍后重试。' },
  PROVIDER_NOT_FOUND: { message: '供应商不存在，可能已被删除。' },
  PROVIDER_IN_USE: { message: '这个供应商正在使用中，不能删除。', hint: '先把其他供应商设为使用中。' },
  MODEL_NOT_SELECTED: { message: '还没有为这个供应商选择模型。', hint: '先选择模型再设为使用中或测试生成。' },
  // V1-B2：测试未保存的配置时，已保存的密钥只会发给原来的地址
  API_KEY_REQUIRED: { message: '地址改了，需要重新填写 API 密钥。', hint: '已保存的密钥只会发给原来保存的地址。' },
  NO_ACTIVE_PROVIDER: { message: '没有可用的模型供应商。', hint: '到供应商中心配置并启用一个。' },
  AI_OUTPUT_INVALID: { message: 'AI 生成的内容没有通过校验。', hint: '可以重新生成，或手动修改后保存。' },
  UPSTREAM_UNAUTHORIZED: { message: '供应商拒绝了密钥。', hint: '检查密钥是否正确、是否有该模型的权限。' },
  UPSTREAM_NOT_FOUND: { message: '供应商地址不存在。', hint: '检查 Base URL 是否填对（通常以 /v1 结尾）。' },
  UPSTREAM_RATE_LIMITED: { message: '供应商限流了。', hint: '稍后再试，或检查额度。' },
  UPSTREAM_SERVER_ERROR: { message: '供应商服务出错。', hint: '一般是对方的问题，稍后再试。' },
  // D8（K6）：finish_reason 是 length / max_tokens 一类，details.finish_reason 给原值
  UPSTREAM_OUTPUT_TRUNCATED: { message: '模型的回复太长被截断了。', hint: '再试一次，或在补充要求里让它写短一点。' },
  UPSTREAM_INVALID_RESPONSE: { message: '供应商返回的内容无法识别。', hint: '确认它兼容 OpenAI 接口格式。' },
  UPSTREAM_TIMEOUT: { message: '供应商响应超时。', hint: '检查网络或代理设置。' },
  UPSTREAM_UNREACHABLE: { message: '连不上供应商。', hint: '检查地址、网络和 TLS 证书。' },

  // 通用
  UNAUTHORIZED: { message: '鉴权失败，请在开发者面板检查临时 API Key。' },
  PAYLOAD_TOO_LARGE: { message: '内容超过大小上限。' },
  UNSUPPORTED_MEDIA_TYPE: { message: '文件格式不受支持。' },
  TOO_MANY_REQUESTS: { message: '操作太频繁，请稍后再试。' },
  NOT_IMPLEMENTED: { message: '这个功能后端还没有实现。' },
  SERVICE_UNAVAILABLE: { message: 'Core 尚未连接，请检查非生产 API 服务。' },
  // D24 §6.1：作为 SERVICE_UNAVAILABLE 的 details.reason_code 出现
  DATA_UPGRADE_FAILED: { message: '数据升级没完成，角色数据暂时读不到，微信回复已暂停。', hint: '重启 Stella 会自动再试一次；还不行就到「诊断与日志」导出诊断包发给集成方。' },
  BAD_GATEWAY: { message: '上游服务请求失败。' },
  GATEWAY_TIMEOUT: { message: '上游服务请求超时。' },
  INTERNAL_ERROR: { message: '后端出错了，请稍后重试。', hint: '反复出现时到诊断页导出日志。' },
  PROXY_UNAVAILABLE: { message: '无法连接本地后端。', hint: '确认后端服务（python -m app）正在运行。' }
}

/** 未登记 code（NOT_FOUND、HTTP_ERROR 等通用码）时按状态码给的兜底文案 */
export const STATUS_COPY: Record<number, string> = {
  400: '请求格式错误。',
  401: '鉴权失败，请在开发者面板检查临时 API Key。',
  403: '跨角色访问被拒绝，请检查当前选择的角色上下文。',
  404: '记录不存在或在当前角色/scope 不可见。',
  405: '请求方法不受支持。',
  409: '操作与当前状态冲突，请刷新后再试。',
  413: '内容超过大小上限。',
  415: '文件格式不受支持。',
  422: '请求参数无效。',
  429: '操作太频繁，请稍后再试。',
  500: '后端出错了，请稍后重试。',
  501: '这个功能后端还没有实现。',
  502: '上游服务请求失败。',
  503: 'Core 尚未连接，请检查非生产 API 服务。',
  504: '上游服务请求超时。'
}

export const NETWORK_COPY = '无法连接 API，请检查连接后重试。'
export const FALLBACK_COPY = '请求失败，请重试。'

/** code 优先；未登记的 code 才看状态码；没有状态码视为网络失败。 */
export function errorCopy(code: string, status: number | null): ErrorCopy {
  const byCode = ERROR_CODE_COPY[code]
  if (byCode) return byCode
  if (status === null) return { message: NETWORK_COPY }
  return { message: STATUS_COPY[status] ?? FALLBACK_COPY }
}
