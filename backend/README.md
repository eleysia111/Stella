# Stella Desktop API

本地 FastAPI 适配层。Core 权威仓库为 `D:\stella`；`create_app()` 只使用传入 `StellaService` 已持有的 runtime/store，不自行管理宿主生命周期。默认开发入口 `python -m app` 仅绑定 `127.0.0.1:8765`，缺少 runtime 时业务端点返回 503，原 `GET /api/v1/status` 保持真实 degraded 状态。

## N7 桌面分发入口（2026-11-11）

桌面宿主使用 `app.sidecar` / `stella-backend-x86_64-pc-windows-msvc.exe`：它拥有真实Core与API生命周期，只绑定随机loopback端口，必须显式提供`--data-dir`绝对路径，通过stdin JSONL v1注入临时密钥。它不依赖用户Python安装；无供应商/渠道也能管理设置与角色。协议、错误fixture、F14接线、资源与完整命令见 [N7 sidecar契约](../docs/BACKEND-N7-SIDECAR-CONTRACT.md)。历史`stella --serve`的环境变量配置不适用于这个独立桌面入口。

从仓库根构建和验收：

```powershell
uv venv .venv --python 3.12
uv pip sync --python .venv/Scripts/python.exe backend/packaging/requirements-build.txt
.\.venv\Scripts\python.exe backend/packaging/build_sidecar.py --core-root D:/stella-c3-role-switch
.\.venv\Scripts\python.exe backend/packaging/smoke_sidecar.py --core-root D:/stella-c3-role-switch
.\.venv\Scripts\python.exe backend/packaging/smoke_sidecar.py --exe backend/dist/sidecar/stella-backend-x86_64-pc-windows-msvc.exe
```

输出EXE、SHA256与版本/revisions manifest；源码/冻结smoke只访问临时目录与本机HTTP，包含角色切换后恢复、供应商持久化及EOF清理。Windows x64是本轮目标；Tauri安装包实机、其它OS、真实LLM/微信不在此次自动化验收声明内。

N7构建环境由`constraints-win-x64.txt`完整锁定38个实装包；`requirements-build.txt`同时引用完整清单、约束与API直接依赖。使用上述无seed的`uv venv`与`uv pip sync`保持一致，构建会拒绝额外或版本不同的包；不要复用下面历史开发步骤创建的含pip/editable包环境。

## 开发与验证

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pip install -e D:\stella
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q app tests
```

2026-10-25：后端全套 **81 passed**，compileall 通过；前端 API 契约 Node 测试 3 项通过。测试只用临时 SQLite 与 HTTPX MockTransport，未连接真实微信/LLM。Starlette TestClient 对 httpx 有一条既有弃用提醒。

## 鉴权、runtime 与包络

所有 `/api/v1/*` 使用启动时 `X-API-Key`，至少 32 字符；未配置返回 503，缺少或错误请求 key 返回 401。`/healthz` 和 CORS preflight 免认证；Host/CORS 限本机。宿主用 `STELLA_DESKTOP_API_ENABLED=1` 在已有 `stella --serve` 生命周期内承载 API，临时 key 经 `STELLA_API_KEY` 提供。`STELLA_API_PORT` 可修改独立入口端口，`STELLA_API_RELOAD=1` 开启开发重载。

`create_app(stella_service=service, api_key=launch_key)` 使用 `service.runtime`；拒绝孤立或不属于 service 的 runtime。阻塞 store、Core 与加密调用在线程池执行，供应商网络探测为异步 HTTPX。API 不修改 runtime/provider 或 frozen config。

成功包络 `{success:true,data:...,error:null,meta:{timestamp,request_id}}`；错误使用 `error.code/message`。422 不含原始输入值，500 日志只记录异常类型。列表 `data={items,total,page,pageSize}`，详情/创建/更新 `data` 为对象。完整 method/path 与测试映射见 [API-COVERAGE.md](../docs/API-COVERAGE.md)。

## 数据端点

- 状态：GET `/status`、`/status/health`、`/status/system-info`、`/status/stats`。
- 设置：GET/POST `/settings`、GET `/settings/{api,providers,advanced}`、POST `/settings/api`、POST `/settings/providers`、PUT/DELETE `/settings/providers/{id}`、POST `/settings/providers/{id}/test`。
- 记忆：GET/POST `/memory`、GET/POST `/memory/search`、GET/PUT/DELETE `/memory/{id}`。
- 联系人：GET/POST `/contacts`、GET/PUT/DELETE `/contacts/{id}`。
- 角色：GET/POST `/roles`、GET/PUT/DELETE `/roles/{id}`、POST `/roles/import`。
- Provider 扩展：GET `/settings/providers/{id}`、GET `/settings/providers/{id}/models` 通过已保存的后端密钥代理 OpenAI-compatible `/models`，最多 8 秒/1 MiB，模型 ID 排序去重；Provider 支持 `selected_model`（省略 PATCH 不清除）；POST `/settings/providers/{id}/test` 返回 `latency_ms`，失败返回脱敏 502/504 包络。
- P0 角色管理：GET `/roles/list`；GET/POST `/roles/{id}/persona-prompt`（validate/update 子路径）；GET/POST `/roles/{id}/world/{file}`（validate/update 子路径）；POST `/roles/{id}/world/validate-strict`；ZIP POST `/roles/import` 支持旧 ZIP 与 `.stella`，GET `/roles/imports` 与 `/roles/imports/{import_id}/export`，以及 GET `/roles/{id}/export`（导出 `.stella`）。Persona/world 修改仅原子保存，Core 重启后生效；包导入只存未激活 catalog，不执行包内容。
- 角色素材：POST `/roles/{id}/assets/upload`（`role_id` 为 1–64 位小写 slug；`type=avatar|illustration` + PNG/JPEG/WebP 文件；头像≤2 MiB、立绘≤5 MiB），GET `/roles/{id}/assets/{type}`（支持 ETag / Last-Modified 条件请求）、DELETE `/roles/{id}/assets/{type}`（移除覆盖并恢复默认）。覆盖保存在 `runtime.data_dir/role_assets/{role_id}`，不会改写角色包默认素材或源码目录。
- 角色工作室：POST `/roles/studio/ai-complete` 只调用当前运行中 Core service 的 provider/model，返回 `source=llm` 候选，不保存。
- P0 备份：POST `/config/backup/create`、GET `/config/backup/list`、DELETE `/config/backup/{backup_id}`、POST `/config/backup/{backup_id}/restore`。恢复先做 SQLite integrity/外键与完整 schema 定义校验（表、索引、触发器、视图），API 排空在途请求后调用现有 Core service：停止后台工作、关闭共享 memory/history 连接、保存回滚快照、恢复并重开连接；失败时尝试回滚。成功返回回滚快照 id。
- P0 关系只读投影：GET `/contacts/list`、`/contacts/{entity_id}/relationship`、`/contacts/{entity_id}/relationship-evidence`、`/contacts/{entity_id}/emotion`；均要求 `scope_id`，缺失状态返回 404。
- 诊断：POST `/diagnostics/run`、GET `/diagnostics/logs`、GET `/diagnostics/logs/stream`（认证 SSE，支持 `after_id` / `Last-Event-ID`，首连最近 20 条、每秒最多 50 条、15 秒 heartbeat）、GET `/diagnostics/export`。

以上均以 `/api/v1` 为前缀。记忆 GET/PUT/DELETE 与所有联系人操作必须用 query `scope_id`；记忆 POST 在 JSON 中提供 `scope_id`。无 scope 422，跨 scope 或其他角色的记忆详情/修改/删除为 404。

```http
POST /api/v1/memory
X-API-Key: <宿主临时 key>
Content-Type: application/json

{"scope_id":"scope-a","title":"偏好","content":"喜欢橘猫","tags":["偏好"]}
```

GET 列表支持 `page/pageSize/search`；记忆另支持重复 `tags` 参数（全部匹配）及 `sortBy/sortOrder`。GET `/memory/search?scope_id=scope-a&q=猫` 为前端文本筛选，返回 camelCase DTO。旧 POST `/memory/search` 保持 HybridRetriever 契约：必须 scope_id，显式 scope_ids 才查最多 10 个 scope；支持 keyword/query、layer、entity_ids、带时区时间、分值、lifecycle、limit/offset、来源事件时间/TTL。fallback/degraded 标记真实，搜索不 touch。

记忆写入使用 Core put，更新保留内部字段，删除为 tombstone。联系人与角色管理资料存在同一个 store 的 desktop_documents 命名空间；联系人附带只读 Core profile，资料不是关系证据，删除联系人保留记忆。角色 JSON 导入不读路径、不执行内容、不激活任意代码。Bundled Shiroha persona/world 编辑安全校验后原子保存为文本/YAML override，并备份原文件；服务需重启后加载 persona 文本覆盖，API 不在线替换当前 runtime。ZIP 只接受受限文件名单和容量；导入做完整 strict 校验，保存为 inactive catalog 归档，不执行包内 Python。SQLite 备份创建/列出/删除可用；恢复运行 Core 停机屏障、共享连接重开及失败回滚，仅经过临时 SQLite 测试，生产运行恢复未执行。

## 设置、密钥与探测

分组更新合并字段；providers 数组替换目录，同时按 id 保留空/省略 apiKey 的旧密钥。供应商重复 id 409，不存在 404。密钥默认用当前 Windows 用户的 DPAPI 加密。其他平台必须由宿主经 `create_app(desktop_encryption_key=...)` 注入稳定 Fernet key（Fernet.generate_key 格式），由宿主在数据库之外安全保存；不能使用每次变化的临时 API key。缺少可用保护方式则拒绝非空密钥写入。读出 `apiKey=""` 与 `apiKeyConfigured`；空 key 保留，删除供应商才移除。更换 Windows 用户或加密 key 后无法解密旧密文，受控返回 503。

`api.apiKey` 仅接受空字符串，临时 X-API-Key 不是可保存设置；前端 host-managed apiKeyConfigured 状态可保存其余偏好。前端 localStorage helper 去掉 apiKey；设置加载远程或本地数据前都会清理旧缓存中的明文，包括嵌套 provider key。保存返回 `applied=false/requires_restart=true`：宿主尚未加载这些偏好，重启本身不保证应用；缓存/自动备份开关不是能力声明。

供应商测试只对保存地址 GET models，不发送生成请求。root 归一化为 `/v1/models`；`/v1` 变 `/v1/models`；chat/completions、embeddings、models 后缀替换为 sibling models，其他路径前缀保留。禁环境代理与重定向，8 秒整体取消期限及单次网络期限，1 MiB 响应上限；502/504 无上游正文或凭证。成功仅表示 models 返回合法 data 数组。

## 状态、诊断及待完成项

health 在同一 store transaction 只读 SELECT，未知 cache/network 标 offline；关闭数据库标 error。stats 为桌面全局有效记忆与管理资料计数，不返回跨 scope 内容；calls 为本进程 UTC 当日通过鉴权的 API 调用数（含当前请求），uptime 为 API 进程时间。

diagnostics/run 仅 checks=database/runtime，本地只读、不联网、不执行上传代码。logs/export 仅导出白名单动作/时间/固定类型统计字段，去掉 subject、正文、路径、token、任意 detail 字符串。logs 支持 page/pageSize；export 仅 JSON，limit≤1000/offset，不接受文件路径。

Tauri key 生成/IPC、scope 选择器、现有页面/store 接线及类型错误仍待完成。API service 提供显式 memoryService/contactsService.setScopeId，未选择 scope 不发查询。在线数据库恢复有 Core 协调实现，但尚未在生产服务执行；本轮没有启动生产服务验收。
