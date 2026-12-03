# 知识库时效治理

外部政策到期次日退出检索。超过复审时间的文档按配置排除或带过期引证。每日任务将状态落库，并通知文档负责人。

## 配置与运行

使用 Python 3.11+、SQLAlchemy 2、Alembic 和 PostgreSQL 16。将 `migrations/versions/kb1945_freshness.py` 加入宿主的 Alembic 版本目录，接入时将 `down_revision` 指向宿主当前迁移头，再运行 `alembic upgrade head`。独立验收使用包内迁移，创建租约记录和通知待发表。文档、类别、版本、切片由宿主管理。迁移与作业使用同一个 PostgreSQL search path 定位租约和通知表。

| 环境变量 | 用途 |
| --- | --- |
| `KB_DATABASE_URL` | 从部署密钥配置读取的 PostgreSQL DSN。worker 使用直连或保持会话的连接池 |
| `KB_SERVICE_ACTOR_ID` | 作业身份 UUID，用于审计 |
| `KB_TIMEZONE` | 业务时区，默认 `Asia/Shanghai` |
| `KB_OVERDUE_POLICY` | `exclude`（默认）或 `label` |
| `KB_POLICY_CATEGORY_CODE` | `kb_category.code` 中「外部政策信息」的实际种子代码 |
| `KB_DOCUMENTS_SCHEMA` | 知识文档和类别所在 schema，缺省为连接 search path |
| `KB_DOCUMENTS_TABLE`、`KB_CATEGORIES_TABLE` | 默认 `kb_document`、`kb_category`，仅表名不同的部署可覆盖 |
| `KB_NOTICE_ADAPTER` | 接收 `Notice` 的内部适配函数，格式 `module:function` |

部署时在实际知识 schema 回读 `SELECT code, name FROM kb_category WHERE deleted_at IS NULL`，核对选择「外部政策信息」。该类别与「价格与政策」分开。配置为空、值不存在或复审策略无效时先处理配置错误。worker 在变更前检查配置，未知类别代码在检索端也会拒绝返回知识来源。

在 S2-INFRA 宿主调度器配置每天 `00:05`（业务时区，cron `5 0 * * *`）运行 `python -m worker`。连接在整个任务期间持有 PostgreSQL 会话级 advisory lock，状态和通知确认都在该会话提交。第二个 worker 未取得锁时正常退出。部署应为 worker 禁用事务级连接代理切换，以便多个事务复用持锁会话。

状态变更和通知事件同事务保存。每条推送成功后单独写确认，未确认事件在再次运行时重试，其他成功的条目仍保留确认。连接中断使该任务停止后续发送，已在网络中的请求可能先到达，通知适配器按 `Notice.id` 幂等处理。可用 `KB_NOTICE_ADAPTER=notification_stub:json_notice` 本机查看虚构通知 JSON。会所字段对集团共享文档为空。标准输出含已取得租约、状态变更数与本次通知确认数。

## 文档与日期

| 条件 | 每日作业 | 在线查询 |
| --- | --- | --- |
| 外部政策在 `effective_to` 当日 | 保留原有效状态 | 按复审时效与原权限处理 |
| 外部政策的 `effective_to` 早于今天 | 置为 `offline`，通知负责人 | 从次日 00:00 起排除，调度未运行时也适用 |
| 文档的 `next_review_at` 严格早于当前时刻 | `active` 变为 `review_overdue`，通知负责人 | 时间相等时仍可用。逾期取 `exclude` 或 `label` |
| 两条规则同时成立 | 下线优先，只写下线通知 | 排除 |
| `review_overdue` 且 `exclude` | 保持复审状态 | 排除 |
| `review_overdue` 且 `label` | 保持复审状态 | 允许检索，逾期引证的 `expired=true`，回答前加「注意：部分来源已过复审期」 |

文档元数据按宿主模型使用 `kb_document.category_id`、`owner_staff_id`、`status`、`effective_to`、`next_review_at` 和 `current_version_id`。外部政策通过带组织及会所范围的 `kb_category.code` 识别。`effective_to` 为 date，`next_review_at` 为带时区时间。线上仍授权的 `active` 和 `review_overdue` 是可参与时效判定的状态，草稿、软删除与下线文档维持状态。此前已记为 `expired` 的到期外部政策也会下线。

## 接入检索和问答

1. 以宿主 SQLAlchemy 表创建 `retrieval.KnowledgeTables(documents, categories, versions, chunks)`，根据可信 IAM 当前组织及会所构造 `Scope`。传入既有可见条件，包含已通过授权的空间、岗位、会所和员工或会员受众。同组织共享行可参与已有授权判断。权限条件须绑定到当前文档、版本或切片。若依赖 `kb_space` 等其他表，使用关联 `EXISTS`，例如按当前文档的 `space_id`、`org_id` 关联其空间，再判断空间的可见范围。查询会拒绝直接引入额外 FROM 表的权限条件。
2. 在关键词和向量各自计算 top-k **之前**，将 `select_eligible_chunks(kb, scope, visibility, now=request_time)` 用作共同 SQL 查询。将宿主原有 `kb_document.status = 'active'` 的固定过滤替换为该查询内的时效条件。对查询追加关键词匹配或向量距离排序及 limit。`kb_chunk.is_active`、`kb_document_version.is_current` 和文档的当前版本引用必须一致，软删除的文档、版本、切片均排除。向量模型、检索排名和原权限由宿主保持。
3. 原文查看使用同一查询附 `chunk_id`，无匹配时让宿主返回 404。前后切片也应用同样条件。
4. 将鉴权后的排序切片 ID 与原可见条件交给 `answer_question`，再次核对数据库状态。`answer_from_sources` 接入宿主的证据、引用校验与回答生成回调，返回既有 `answer_markdown`、`points`、`citations` 和 `refused` 等字段。适配器保留原有引证字段，补正 `expired`。复审过期来源进入生成上下文时显示一次提示。没有可验证引证时返回拒答，清空回答要点和引证。宿主负责补齐 API 的追踪号、知识缺口号、阶段耗时等字段，并保留日志及复核流程。缓存命中也须校验授权和时效，或使用随状态和期限失效的缓存策略。

同一次检索、看原文和回答应传入相同的 `now`，以复用冻结时钟及业务时区。代码从 `kb_chunk.text` 读取证据正文，文档表不需要正文列。

## 复验

在 Mac 或 Linux 配置 PostgreSQL 16 的工具目录，从本目录运行下列命令。测试使用虚构数据，临时数据库通过权限 0700 的 Unix socket 连接，测试结束后清理。

```sh
python -m pip install -r requirements.txt
kb_test_output=$(mktemp -d)
PG_BIN=/path/to/postgresql-16/bin PYTHONDONTWRITEBYTECODE=1 \
  python run_tests.py --junitxml="$kb_test_output/results.xml"
printf 'JUnit test output: %s\n' "$kb_test_output/results.xml"
```

`evidence/` 保留随包交付的测试结果。复验生成的报告保存在本次临时目录。

若 PostgreSQL 16 已安装 pgvector，可以追加原生余弦距离的集成复验。它分别在作业落库前后检查向量 top-k、权限过滤及答案引证。

```sh
PG_BIN=/path/to/postgresql-16/bin PYTHONDONTWRITEBYTECODE=1 \
  python run_tests.py verify_pgvector.py --junitxml="$kb_test_output/results-with-vector.xml"
```

| 原验收 | 实测定位 |
| --- | --- |
| 政策截止日次日下线 | `test_policy_active_until_next_day_in_official_tables`，北京时间 23:59:59 active，次日 00:00:00 offline |
| exclude 和 label 的检索与回答 | `test_online_keyword_vector_source_and_answer_follow_policy`，分别在状态落库前后用真实 PostgreSQL 全文排序与固定向量排序夹具验证限额前 SQL 过滤、`expired` 和警示前缀 |
| 同日重复任务无重复通知 | `test_same_day_worker_replay_has_two_notifications_then_none_including_shared_document`，两次通知为 2、0，且各负责人正确 |

测试同时覆盖授权范围和共享站点、旧版本或停用切片、错误配置、部分通知失败、确认丢失以及真实租约连接断开。详情见 [测试输出](evidence/pg16-acceptance.txt) 和 [JUnit XML](evidence/test-results.xml)。
