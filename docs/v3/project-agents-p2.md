# 项目问答 P2 配置指南

P2 沿用原工作台和项目管理接口。管理员可按项目启用代码查询、公开搜索和运行排障。数据源各自有角色限制，员工只能使用其当前角色允许的能力。退款查询继续读取合成记录。

## 部署配置

- **代码**。用 `V3_PROJECT_REPOSITORY_ROOTS` 登记仓库标识与 API 进程可读取的绝对目录，例如 `{"order-service":"/repos/order-service"}`。容器中将 Git 仓库以只读方式挂载在该目录。升级已有环境后，运行原有数据库迁移命令创建代码项目表。在「项目管理 → 代码项目」登记项目定位、仓库、完整提交编号和相对仓库根目录的可查目录。可附一份不超过 64 KiB 的 UTF-8 Markdown 或文本说明，供管理员在该页面查看。系统在保存时检查提交和目录，目录清单过大时提示缩小范围。工作树修改、二进制文件和凭据配置文件不会作为代码证据返回。
- **公开搜索**。将 `V3_PROJECT_WEB_URL` 配置为部署方控制的 SearXNG 完整查询地址，例如 `http://search:8080/search`。实例须启用 JSON 格式。员工明确要求查询公开资料、且问题包含已批准主题时，系统只发送配置里的公开搜索词。结果只展示搜索摘要和链接，服务器不访问结果网址。[SearXNG 查询接口](https://docs.searxng.org/dev/search_api.html)
- **运行排障**。复用 V3 的日志位置和 `logs.view` 权限。项目绑定 `api`、`worker` 或其 `.stdout`、`.stderr` 来源。设置 `worker_overview` 后可读 Worker 心跳和任务计数，需同时绑定 `worker`。排障证据不会传给生成模型。

## 项目配置示例

在「项目管理 → 代码项目 → 新建代码项目」选择来源。直接通过本机地址访问 Windows 源码版时，可切换本机盘符，也可粘贴仓库的完整路径。服务器或容器的本机浏览范围由挂载目录和 `V3_CODE_LOCAL_ROOT` 决定。页面的「从 Git 地址导入」支持公网 HTTPS 仓库，可从列表选分支或标签，再勾选可查目录。

导入私有仓库时，可以直接在页面填写有仓库读取权限的访问令牌。Git 用户名默认为 `x-access-token`，也可以按 Git 服务的要求填写。令牌仅用于当前导入对话框里的版本读取和拉取，请通过 HTTPS 或本机工作台提交。换仓库地址、保存或关闭对话框时清空令牌。以后选新的提交时，可以在对话框中重新填写。

如果 HTTPS 由反向代理终止，代理需转发 `X-Forwarded-Proto: https`，并在 Uvicorn 的 `FORWARDED_ALLOW_IPS` 中配置实际与 API 直连的受信任代理地址，使 API 能识别原请求的 HTTPS 协议。

需要维护共享凭据时，也可以使用原有的部署侧配置。在 `V3_CODE_GIT_CREDENTIALS` 中用完整仓库地址绑定用户名和令牌环境变量名。页面留空时，系统会尝试使用已经部署的凭据。

选中版本后系统记住具体提交。远端版本只拉取所选版本，需 Git 2.37 或更新版本，单个版本最多 128 MiB。受管仓库保存在 `V3_CODE_REPOSITORY_DIR`，默认 `data-v3/code-repositories`，内置 Compose 给该目录挂载持久卷。恢复数据库备份时也需要恢复该目录，或重新导入相应提交。本机仓库应保留已选提交。

以 `system.manage` 管理员调用 `GET /api/v3/admin/projects/{project_id}` 取得当前配置，再对同一路径执行 PUT，提交修改后的完整 `config`。新建项目时可直接使用 PUT。以下用占位符表示环境中的角色、知识库和提交。

```json
{
  "name": "退款研发与排障",
  "enabled": true,
  "role_ids": ["<项目角色 ID>"],
  "knowledge_space_id": "<资料库 ID>",
  "knowledge_topics": {"退款": "退款审核规范", "版本发布": "资料版本发布规范"},
  "refund_ids": ["R123", "R456"],
  "refund_role_ids": ["<项目角色 ID>"],
  "refund_reason_role_ids": [],
  "routing_mode": "rules_only",
  "code": {
    "role_ids": ["<研发角色 ID>"],
    "project_id": "<代码项目 ID>",
    "topics": {"退款实现": "review_refund"}
  },
  "web": {
    "role_ids": ["<项目角色 ID>"],
    "topics": {"支付退款": "支付退款公开接口文档"}
  },
  "operations": {
    "role_ids": ["<运维角色 ID>"],
    "sources": ["worker"],
    "worker_overview": true
  }
}
```

代码查询和测试退款查询独立执行。同一轮明确请求两项且有权使用两项时，两项可并行。已有项目的固定文件范围仍可沿用，也可切换到新的代码项目。旧客户端可继续发送 `code_after_refund_status`，该字段不再参与代码查询。

在员工工作台可依次试问「从知识库查版本发布规范」「查退款代码调用链」「联网查支付退款公开文档」「查 Worker 运行日志的超时」「查看 Worker 心跳和任务积压」「退款单 R123 为什么待审核，查退款代码实现」。打开各类引用，核对提交、网址或服务来源，再在明细中查看路由和实际执行顺序。

同一能力可绑定到多个项目。移除绑定、修改仓库提交或允许路径、撤销角色时，旧回答会重新做权限校验。修改公开搜索的预设词也会撤回旧主题结果的访问。现有 P1 配置可继续使用原入口和原项目会话。

## 路由评估

从仓库根目录运行 `backend/.venv-v3/Scripts/python.exe tools/v3/evaluate_project_routing.py`，评估随工具附带的合成样本。输出包含分类正确率、各能力的漏选和误触发、路由耗时及决策耗时。默认使用模拟决策结果，评估过程不访问网络。

配置专用百炼工作空间地址 `V3_DECISION_URL` 和凭据 `V3_SECRET_DECISION` 后，可追加 `--env-file v3.local --live` 对可外发的合成问句执行真实联调。配置文件保存在本机私有位置，输出不包含凭据。

`V3_DECISION_MODEL` 是百炼决策模型 ID，默认 `decision-model-preview`。升级到仍支持 System One 协议的模型时，在 `v3.local` 或部署环境中修改此项并重启 API。离线评估工具每次启动时读取配置。

## 项目路由方式

在「项目管理」的项目列表中为某个项目选择路由方式并保存。配置单个项目时也可以在「路由方式」中修改，随项目一起保存。切换从下一轮问答起生效，无需重启 API。管理接口为 `PATCH /api/v3/admin/projects/{project_id}/routing`，请求体只需传一个字段，例如 `{"routing_mode":"chat_model"}`。

| 路由方式 | API 值 |
| --- | --- |
| 仅用本地规则 | `rules_only` |
| 本地规则 + 普通模型 | `chat_model` |
| 本地规则 + 百炼决策模型 | `bailian_decision` |

普通模型复用 `V3_MODEL_BASE_URL` 和 `V3_MODEL_KEY_REF` 指向的密钥。可用 `V3_PROJECT_ROUTE_CHAT_MODEL` 指定路由模型，留空时使用 `V3_CHAT_MODEL`。模型需支持百炼兼容 Chat Completions 的非思考模式和严格 JSON Schema 输出。专用决策模型仍使用 `V3_DECISION_URL`、`V3_DECISION_KEY_REF` 和 `V3_DECISION_MODEL`。

```dotenv
V3_PROJECT_ROUTE_CHAT_MODEL=qwen3.8-flash
```

修改模型连接环境变量后需重启 API。现有 `V3_DECISION_TIMEOUT` 适用于两种模型路由，分数阈值只用于专用决策模型。

升级后，旧项目仍按原来生效的路由方式运行。旧的 `cloud_routing` 和 `V3_PROJECT_ROUTE_PROVIDER` 仅用于解析尚未保存为新版格式的项目。保存项目路由后，以该项目保存的方式为准。

后端优先使用项目规则。确需调用普通模型时，只发送通过白名单检查的问句、当前员工可用的候选能力，以及是否已有可用退款单号。退款单号留在本地。后端校验返回，再由项目检查权限并执行只读查询。日志明细中的「普通模型路由」说明本次使用了该模型。

从仓库根目录运行以下命令可分别测量两种方案。切换参数只作用于本次脚本。

```powershell
backend/.venv-v3/Scripts/python.exe tools/v3/evaluate_project_routing.py --env-file v3.local --live --provider chat --include-holdout
backend/.venv-v3/Scripts/python.exe tools/v3/evaluate_project_routing.py --env-file v3.local --live --provider system_one --include-holdout
```
