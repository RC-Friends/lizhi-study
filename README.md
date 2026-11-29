# 栗知自习室 · Lizhi Study

[![CI](https://github.com/RC-Friends/lizhi-study/actions/workflows/ci.yml/badge.svg)](https://github.com/RC-Friends/lizhi-study/actions/workflows/ci.yml)

「栗」是陪练小栗，「知」是每天积累的一点知识。一个可以独自练习、邀请朋友监督，也可以与 AI 同场答题的行测自习室。

给备考朋友使用的刷题站：自主组卷、错题本、收藏和笔记、学习统计，以及与小栗或 JEV 对战。游客可以查看已完成的答题记录；考生使用口令登录，JWT 保存在浏览器本地。

组卷以材料为单位：抽到一篇材料，就连续做完它关联的全部小题，下一小题仍可对照材料。普通抽题、智能组卷和指定重练均遵循此规则；题量作为目标值，按完整材料组调整，最多 100 题。错题、收藏和未练题用于选中材料，同材料的其他小题一并加入；模块、来源和图文条件则必须整组满足。

人和多模态 LLM 同时开始答题。模型的讲解与选项在考生交卷前保持封存；双方交卷后比较答案、正确率和各自用时，确认后进入下一题。模型提供面向用户的公开解题说明，并用工具提交选项；不展示隐藏推理。JEV 使用原生结构化决策接口，图题可由独立视觉助手转写。

部署分成五个服务：

| 服务 | 内容 | 持久化 |
| --- | --- | --- |
| frontend | React 静态页面、Nginx API 与题图转发 | 无 |
| backend | API、JWT 验证、模型任务执行，可多副本 | 无本地数据卷 |
| database | PostgreSQL，答题记录、笔记、档案与任务 | 独立数据卷 |
| redis | 跨实例通知、全局限流、临时陪练流式内容 | 独立数据卷，AOF |
| seaweedfs | 私有 S3 题库、题图及版本清单 | 独立数据卷 |

代码、镜像与部署范例不依赖特定内网、仓库或集群。实际地址、密钥、口令与生成的部署文件只保留在被 Git 忽略的本地配置中。题库和题图不进入应用镜像。

## 启动

需要 Node.js 24、Python 3、Docker Engine 与 Docker Compose v2。已经有资源包时，可跳过下载与整理步骤。

```bash
npm ci
python3 -m pip install -r requirements.txt
python3 scripts/download_sources.py
python3 scripts/download_images.py
python3 scripts/build_dataset.py
python3 scripts/validate_dataset.py
npm run resources:pack -- --output=artifacts/resources-v1
npm run stack:prepare -- --bundle=artifacts/resources-v1
```

`stack:prepare` 生成独立的考生口令、超级管理员口令、JWT 签名密钥、数据库与 Redis 密码，以及分开的 S3 读取/发布凭证。两个登录口令分别在 `.env.stack` 的 `SITE_PASSWORD` 和 `SUPERADMIN_PASSWORD`；已有配置不会被覆盖。

```bash
docker compose --env-file .env.stack build
docker compose --env-file .env.stack up -d --wait database redis seaweedfs
docker compose --env-file .env.stack run --rm --no-deps -T \
  -v "$PWD/artifacts/resources-v1:/bundle:ro" backend \
  node scripts/upload-resources.mjs --source=/bundle --credentials-stdin \
  < deploy/local/seaweedfs-publisher.json
docker compose --env-file .env.stack up -d --wait --scale backend=2
```

访问 `http://127.0.0.1:3210`。要从局域网访问，将 `.env.stack` 中 `APP_BIND` 改为 `0.0.0.0` 后重新执行最后一条命令。正式公网入口应配置 HTTPS。

五个服务默认各一个容器；上面的扩容命令启动两个后端容器，用于验证跨实例运行。前端是唯一发布主机端口的服务。

## 配置与部署

- [Docker Compose 与 Kubernetes 部署、资源发布、备份和迁移](docs/DEPLOYMENT.md)
- [状态、任务及接口设计](docs/PROTOTYPE.md)
- [配置字段](.env.example)
- [Kubernetes 数据服务范例](deploy/kubernetes/data.json)、[应用范例](deploy/kubernetes/app.json)
- [题库 JSON Schema](schema/question.schema.json)、[来源与许可说明](docs/DATA_SOURCES.md)
- [标准题库导入、图片范例与在线发布 API](docs/QUESTION_IMPORT.md)
- [游客 AI 监督技能、网页下载与公开统计](docs/OBSERVER_SKILL.md)
- [单考生模式、超级管理员面板与模型配置初始化](docs/ADMINISTRATION.md)
- [知识库 Embedding、Rerank、组合回退与索引维护](docs/KNOWLEDGE_RETRIEVAL.md)
- [BIGAI GS1 原生决策模型自托管接入与微调基准](docs/references/gs1-system-one.md)
- [自动化验收与版本发布](docs/RELEASING.md)、[更新日志](CHANGELOG.md)

首次启动前，可在 `.env.stack` 中填写 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL` 等模型设置，后端只在数据库尚未初始化模型配置时导入一次。此后从页脚「站点管理」登录，统一编辑通用 LLM、JEV、视觉助手、Embedding 和 Rerank；对战、陪练、知识库出题都读取数据库配置。Embedding / Rerank 首次加入已有部署时，也支持只导入一次对应的启动变量。两种检索模型独立启停，缺失或故障时回退到可用步骤，详见[知识库检索说明](docs/KNOWLEDGE_RETRIEVAL.md)。重启或修改旧环境变量不会覆盖面板中的设置。不配置模型也能自主练习和使用演示对战。

## 开发与验证

```bash
npm test
npm run build
```

完整隔离验收可运行 `npx --no-install playwright-core install --with-deps chromium`，然后 `npm run test:ci-stack`。它自动创建独立的 Docker Compose 项目、随机凭证、合成图题和两个后端实例，执行数据库、Redis、SeaweedFS 与真实浏览器测试，结束后删除该测试项目和测试卷。不需要下载真实题库，也不需要模型密钥。需要 Docker Compose 2.24.4 或以上。

本地开发可在 `.env` 配置 `STORAGE_DRIVER=files`、`RESOURCE_DRIVER=files`，运行 `npm run dev` 启动 Vite 与开发后端。文件模式只为离线开发与旧记录迁移保留；容器生产后端强制使用 PostgreSQL 和 Redis。

`node tests/integration/performance.mjs` 可在独立空测试库测量一万次作答的统计和缓存耗时。

`npm run test:postgres`、`npm run test:seaweedfs`、`npm run test:distributed` 需要独立测试服务，使用各测试文件注明的 `TEST_*` 环境变量。`npm run test:stack` 使用 `E2E_BASE_URL`、`E2E_PASSWORD`、`BROWSER_PATH` 访问本机隔离的完整容器栈，真实点击桌面和手机界面；不会调用付费模型。测试输出位于被忽略的 `test-results/`。

数据采集脚本保留来源及固定版本，JSONL 中的图片字段使用相对路径。原始题目、图片和抓取产物不提交到 Git；需要在本地生成资源包并发布到 SeaweedFS。
