# LiteLLM 1.108.33升级验证

> 核对日期：2026-12-25。本文记录离线镜像核对、仓库门禁与演练环境验证。客户生产发布另行批准。

## 1. 选择结论

运行基线从LiteLLM `1.104.8`升级到长期支持分支（LTS）补丁版`1.108.33`，固定镜像为：

```text
docker.litellm.ai/berriai/litellm@sha256:3cb4df70b7ef8029c6b8cbf7421b11b96e4eee9636bb8e49bdf47f4737eef35c
```

- `docker.litellm.ai/berriai/litellm:v1.108.33`、`ghcr.io/berriai/litellm:v1.108.33`、`docker.io/litellm/litellm:v1.108.33`解析为同一OCI index digest（`linux/amd64`、`linux/arm64`及attestation）。不使用`lts`、`latest`、dev或RC标签。
- 升级原因：2026-12-18上游安全公告批次。`1.104.8`位于全部受影响范围内：
  - GHSA-pr9m-xfj5-j534（无凭据经认证失败的Spend Log查询注入获取`proxy_admin`，修复于`1.108.21`/`1.111.1`）；
  - GHSA-6g5v-v6mm-qqfv（大小写混写表单`Content-Type`绕过请求体检查，读取主密钥等环境变量）；
  - GHSA-w3rf-r5cc-8jcg（Spend Log注入与`custom_code` Guardrail沙箱逃逸）；
  - GHSA-9wxp-g93x-vmcv（无凭据伪造花费）；
  - GHSA-p8hg-wgxh-3m7x（OAuth2 MCP发现SSRF）。
  后四项修复于`1.108.33`、`1.112.9`、`1.113.7`、`1.114.1`。
- 选择LTS分支而非`1.112.9`/`1.113.7`/`1.114.1`：安全修复相同；与`1.104.8`跨度最小；LTS持续接收安全回移植；`1.110`起上游改用Rust Redis客户端，2026-12-01测试（`1.110.4`）中该客户端不支持AKS工作负载身份连接仅Entra的Redis，计数会退化为单Pod。`1.108.33`仍为Python `redis` 5.3.1，镜像中无`NativeRedisClient`。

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

## 3. 演练环境验证

（进行中，见下文更新）
