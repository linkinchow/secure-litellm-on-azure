# LiteLLM 1.108.35升级验证

> 核对日期：2026-12-25。本文记录离线镜像核对、仓库门禁与演练环境验证。客户生产发布另行批准。

## 1. 选择结论

> 首轮演练（第3节）使用`1.108.33`（`sha256:3cb4df70b7ef8029c6b8cbf7421b11b96e4eee9636bb8e49bdf47f4737eef35c`）。2026-12-25晚确认LTS已发布`1.108.34`/`1.108.35`，离线对比`1.108.35`与`1.108.33`：222个迁移及整体哈希相同，6个固定哈希的上游文件逐一相同，pypdf/filelock/ddtrace/redis版本相同；基础层glibc更新到2.44-r39；无新安全公告；`1.108.34`起SSO/JWT首次登录按邮箱精确匹配（#60606，本项目管理界面使用用户名密码登录）。因此目标改为`1.108.35`，并补做第3.1节验证。LTS线`1.108`计划支持到约2027-02-10，下一LTS预计为`1.120`。

运行基线从LiteLLM `1.104.8`升级到长期支持分支（LTS）补丁版`1.108.35`，固定镜像为：

```text
docker.litellm.ai/berriai/litellm@sha256:131a01b2ca3ae85d279c5d99b5e97de4aceaee3167d15de8fd344baef80d3556
```

- `docker.litellm.ai/berriai/litellm:v1.108.35`解析为上述OCI index digest（2026-12-25时与`lts`标签相同）（`linux/amd64`、`linux/arm64`及attestation）。不使用`lts`、`latest`、dev或RC标签。
- 升级原因：2026-12-18上游安全公告批次。`1.104.8`位于全部受影响范围内：
  - GHSA-pr9m-xfj5-j534（无凭据经认证失败的Spend Log查询注入获取`proxy_admin`，修复于`1.108.21`/`1.111.1`）；
  - GHSA-6g5v-v6mm-qqfv（大小写混写表单`Content-Type`绕过请求体检查，读取主密钥等环境变量）；
  - GHSA-w3rf-r5cc-8jcg（Spend Log注入与`custom_code` Guardrail沙箱逃逸）；
  - GHSA-9wxp-g93x-vmcv（无凭据伪造花费）；
  - GHSA-p8hg-wgxh-3m7x（OAuth2 MCP发现SSRF）。
  后四项修复于`1.108.33`、`1.112.9`、`1.113.7`、`1.114.1`；`1.108.35`为同一LTS线之后的补丁版。
- 选择LTS分支而非`1.112.9`/`1.113.7`/`1.114.1`：安全修复相同；与`1.104.8`跨度最小；LTS持续接收安全回移植；`1.110`起上游改用Rust Redis客户端，2026-12-01测试（`1.110.4`）中该客户端不支持AKS工作负载身份连接仅Entra的Redis，计数会退化为单Pod。`1.108.35`仍为Python `redis` 5.3.1，镜像中无`NativeRedisClient`。

## 2. 镜像内容核对（与`1.104.8`对比）

| 项目 | `1.104.8` | `1.108.33` |
| --- | --- | --- |
| LiteLLM / proxy-extras | `1.104.8` / `0.4.102.post1` | `1.108.33` / `0.4.110.post3` |
| AnyIO / PyJWT / Prisma / certifi | `4.14.2` / `2.15.0` / `0.11.0` / `2026.10.19` | 相同 |
| pypdf / oauthlib / pyasn1 / dnspython | 低于修复版（由派生层固定） | `6.21.4` / `4.0.1` / `0.6.5` / `2.9.2`（上游已自带，与派生层固定版本相同） |
| filelock / ddtrace | 存在未修复HIGH | `4.3.0` / `4.15.6` |
| Redis客户端 | Python `redis` | Python `redis` 5.3.1，无Rust客户端 |
| Prisma迁移 | 189个 | 222个（新增33个，见下文） |
| `schema.prisma`、`create_views.py` | 原固定哈希 | **已变化**，重新固定`SCHEMA_SHA256`/`VIEWS_SHA256` |
| `prisma_client.py`、`db_url_settings.py` | 原固定哈希 | **已变化**，重新固定`PRISMA_WRAPPER_SHA256`/`DATABASE_SETTINGS_SHA256` |
| `proxy/utils.py`、`proxy/proxy_server.py` | 原固定哈希 | **已变化**，重新固定`UTILS_SHA256`/`SERVER_SHA256` |

Azure数据库适配器依赖的上游内部接口逐项核对：`PrismaWrapper`的`_parse_token_expiration`、`get_rds_iam_token`、`_safe_refresh_token`、`_token_refresh_not_needed`、`_replace_prisma_client_for_token_refresh_locked`，属性`iam_token_db_auth`、`_db_url_env_var`、`_iam_endpoint`、`_reconnection_lock`、`_last_refresh_time`，以及`DatabaseURLSettings.build_writer_url`/`build_reader_url`在新版中均存在；变化集中在类型标注与只读副本的令牌策略（本项目禁用只读副本）。`PrismaClient.check_view_exists`与`proxy_server.lifespan`逐行相同；`proxy_startup_event`有变化，应用包装的`app.router.lifespan_context`与`prisma_client`全局未改。

### 迁移

新增33个迁移（2026-09-15至2026-11-22），均为新增表、列、索引或触发器。另有两个旧迁移`20260823000000_add_spend_logs_api_key_starttime_index`、`20260831120001_spend_logs_litellm_call_id_index`在新版只增加注释，SQL仍为`SELECT 1;`，但文件哈希变化。已在这两个迁移上执行过旧版本的数据库保存旧校验值，因此`schema_migration.py`新增`COMMENT_ONLY_REWRITES`：仅对这两个迁移名、仅在镜像文件为审阅过的新哈希时，接受旧校验值`b4e0497804e46e0a0b0b8c31975b062152d551bac49c3c2e80932567b4085dcd`（`SELECT 1;\n`）。其他不一致仍拒绝。

LTS分支回补了两个时间戳早于`1.104.8`已执行迁移的新迁移：`20260915000000_add_background_interaction_settlement`、`20260921190000_agent_identity`（`1.104.8`最后一个迁移为`20260923000000_add_agent_kill_switch`）。Prisma `migrate deploy`将其作为待执行迁移补执行，但原迁移检查要求严格按顺序追加，演练环境首次S5 plan因此停止（"Database migrations after the approved source history differ from the target image"）。`schema_migration.py`新增`LTS_BACKFILLED_MIGRATIONS`，只允许这两个迁移名乱序；其他迁移仍须按顺序追加，未知名称、重复或校验值不符仍拒绝。每次升级都需重新审阅该集合。

这两个SpendLogs索引在新版由上游迁移作业于`migrate deploy`后另行构建；本项目不运行上游迁移作业，应用进程也禁用schema更新，因此两条索引继续作为operator-managed索引处理（`OPERATOR_MANAGED_SPEND_LOG_INDEXES`不变）。

### 运行时合同

Stage3 `runtime`合同改为LiteLLM `1.108.33`，AnyIO `4.14.2`、PyJWT `2.15.0`及pypdf/oauthlib/pyasn1/dnspython版本不变（上游已自带相同版本，派生层固定保留为防回退约束）。`gpt-6.1`系列识别、`AzureOpenAIGPT5Config`选择及GPT-6 Astra/Sol/Luna目录项要求不变，在派生镜像构建时于镜像内校验（结果见第3节）。

## 3. 演练环境验证（2026-12-25 22:00～23:25 北京时间）

演练环境为客户同构的私有AKS网关（3副本、仅Entra的PostgreSQL与Redis、L3审计、App Gateway入口），升级前运行`1.104.8`。

| 步骤 | 结果 |
| --- | --- |
| Runner CI | 864个测试，仅2个已知ERROR；Traefik container OK；L3 46/0（首轮有1次已知不稳定SSE用例失败，复跑两次均46/0，L3代码未改） |
| 派生镜像 | `stage4-promote-backend-image`构建、签名、CRITICAL扫描通过；镜像内运行时合同与回调导入通过（`litellm 1.108.33`、`callbacks ok`）。`pip check`仅报上游自带的`litellm-admin-mcp`/`mcp`版本冲突（上游原镜像相同，未使用MCP）。Trivy HIGH 9：glibc系统包8、pypdf `CVE-2026-150312`（修复版7.2.0，另行评估） |
| S5 schema plan（首次） | 被迁移顺序检查拦截，原因为LTS回补迁移（见第2节），新增`LTS_BACKFILLED_MIGRATIONS`后通过，待执行33个 |
| S5 schema execute | 33个迁移137秒完成，事后`prisma migrate diff`校验通过。迁移后旧`1.104.8` Pod在新schema上请求全部200、无数据库错误 |
| S5 secrets / S6 / S8 / S9 | 51 / 289 / 63 / 70秒，全部`exit=0`；S6滚动后新Pod启动门禁（上游文件哈希、Azure数据库适配器、schema检查）通过 |
| 模型回归（Pod内） | gpt-5.5、gpt-6.2-sol、DeepSeek-V4-Flash各5项（Responses、带工具含DeepSeek `oneOf`拍平、流式、`reasoning`、Chat）共15项全部200 |
| 端到端（公网入口→App Gateway→L3→网关） | Responses/流式/Chat 200；WebSocket两轮（`previous_response_id`）第二轮正确回答，L3记录`wss` 101 completed；DeepSeek带`reasoning.effort` 200 |
| 安全回归 | JSON请求体带`api_base`：401拒绝；大小写混写表单/多段`Content-Type`：按表单解析返回400，未按JSON执行或转发；无效Key携带伪造guardrail成本：401 |
| 预算 | `disable_budget_reservation: true`在新版仍生效（大请求进行中小请求200）；超额422 `ExceededBudget` |
| 其他 | Redis（仅Entra）`ping`正常、日志无Redis错误或熔断；`/health/readiness` db connected；`/ui/` 200；管理API正常；Spend Logs正常记录花费 |

### 回退演练

- **走框架回退到`1.104.8`不可行**：旧镜像的S5检查不接受222个迁移的历史（"Database migrations after the approved source history differ from the target image"），S6要求匹配的S5回执。
- **应急回退**：`kubectl rollout undo deploy/litellm`约2分40秒回到`1.104.8`，迁移后的数据库上请求全部200。
- **回退后恢复框架管理**：rollout undo把镜像字段记在字段管理者`kubectl`名下，下一次S6 server-side apply冲突停止。`runtime_config_handoff`扩展为接受仅拥有本清单容器镜像与ConfigMap指针的`kubectl`条目后，完整链路（S5→S9）把网关重新部署回`1.108.33`，`kubectl`字段归属被接管，之后的S6 plan `exit=0`，回归与端到端测试再次全部通过。
- **彻底回退**（恢复到迁移前数据库）只能用PostgreSQL时间点恢复，作为最后手段，未演练。

### 3.1 补丁版1.108.35补充验证（2026-12-26 00:12～01:45 北京时间）

演练环境已在`1.108.33`（222个迁移），本轮只换镜像。

| 步骤 | 结果 |
| --- | --- |
| WSL全量对比 | 823个测试，与基线`692b4fd`失败集合完全相同（20个本机环境问题），无新增 |
| Runner CI | 864个测试，仅2个已知ERROR；container OK；L3 46/0 |
| 派生镜像 | 156秒，签名与CRITICAL扫描通过；`litellm 1.108.35`、`callbacks ok`；**Trivy HIGH 1**（仅pypdf `CVE-2026-150312`，glibc的8条已消失） |
| 部署链 | S5 schema 99秒（无待执行迁移）、secrets 49秒、S6 286秒、S8 59秒、S9 68秒，全部`exit=0` |
| 模型回归 | 15项全部200（同第3节） |
| 安全回归 | 与`1.108.33`相同：`api_base`覆盖401、大小写混写`Content-Type` 400、无效Key伪造成本401 |
| 预算 | 预占关闭生效；超额422 |
| 花费写库 | 5次请求，用户与Key花费在请求完成后4～6秒写入数据库（批量写入周期内），与`1.104`行为一致 |
| 端到端 | 公网入口Responses/流式/Chat 200；WebSocket两轮正确；DeepSeek `reasoning` 200；L3记录http与wss |
| 应急回退与恢复 | `kubectl rollout undo`约2分36秒（回到上一版本）；首次正向恢复因测试订阅夜间自动化在00:49再次释放Runner VM而在S6执行开始4秒时中断（集群未改动），重启Runner后重跑：S5→S9全部`exit=0`（S6 261秒），`kubectl`字段归属被接管，之后S6 plan `exit=0` |

## 4. 客户发布注意事项

- `runner_chain.sh`遇到待执行迁移会停止（为常规发布设计）。升级发布须单独执行S5 schema：先plan、核对33个待执行迁移，再按plan哈希execute；之后再跑S5 secrets→S6→S8→S9。
- 发布前记录UTC时间作为时间点恢复的基准；PostgreSQL自动备份应覆盖该时间点。
- 应急回退用`kubectl rollout undo`；恢复后按正常链路重新发布即可（需本次框架修改）。
