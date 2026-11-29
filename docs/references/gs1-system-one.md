# BIGAI GS1 原生决策模型自托管接入指南

北京通用人工智能研究院（BIGAI）开源的 [GS1（General System One）](https://github.com/bigai-nlco/GS1) 是兼容 TypeSafe System One 协议的原生决策模型。与需要生成思维链的通用 LLM 不同，GS1 在单步前向传播中通过交叉注意力决策头直接输出校准后的选项概率分布与置信度，天然契合栗知自习室的「JEV 决策模型」对战模式。

## 协议与能力对齐

- **统一接口**：沿用 `POST {JEV_BASE_URL}/systemone` 与 `GET {JEV_BASE_URL}/models`，请求与响应结构与 [TypeSafe System One API](jev-api.md) 保持一致。
- **可选免密钥认证**：自托管服务无需对外暴露付费 API Key，可在环境变量设置 `JEV_AUTH_REQUIRED=false`，或在「站点管理 → 模型配置 → JEV 决策模型」中取消勾选「服务需要 API Key」。
- **两种图片题策略**：
  1. **原生多模态直传**（开启 `JEV_VISION=true` 或勾选「支持图片输入」）：带图题直接按 GS1 官方图文 `state` 数组格式发送内联 `data:image/...;base64,...`，跳过视觉转写助手（不包含解析图与参考答案）。
  2. **纯文本 + 视觉助手转写**（关闭「支持图片输入」，开启「JEV 视觉助手」）：与 TypeSafe JEV 保持相同流程，并允许 GS1 推理端使用 `--cpu-vision` 释放显存。

## 启动自托管 GS1 推理服务

仓库内置轻量级推理服务脚本 [`scripts/serve_gs1.py`](../../scripts/serve_gs1.py)（基于 Python 标准库 HTTP 服务，按需加载 PyTorch 与 Transformers）。

### 1. 安装推理依赖

推理服务需要独立的 PyTorch / Transformers 环境（不影响仓库默认 Node.js 与题库流水线依赖）：

```bash
pip install "torch>=2.5" "transformers>=5.3.0" pillow accelerate
# 如使用 NVIDIA Ampere/Ada/Hopper 显卡（如 RTX 40 系列、L4、A100），建议安装 FLA 加速内核：
# pip install --no-deps fla-core==0.5.2 flash-linear-attention==0.5.2
```

### 2. 启动原版或考公微调模型

**方式 A：直接加载原版 `bigai/GS1-*` 模型**

```bash
# 启用原生多模态（需要足够显存同时容纳视觉塔与语言模型）
python3 scripts/serve_gs1.py --model bigai/GS1-4B --host 127.0.0.1 --port 8000

# 12GB 显存显卡（如 RTX 4070 SUPER）推荐加上 --cpu-vision 运行纯文本决策：
python3 scripts/serve_gs1.py --model bigai/GS1-4B --cpu-vision --host 127.0.0.1 --port 8000
```

**方式 B：叠加行测微调增量权重（自动无损合并 LoRA + 决策头）**

如果已针对公务员行测四选一微调得到增量状态文件（例如 `best_trainable_state.pt`，含 `LoRA` 与 `decision_head` / `attnres_routers` 参数，**请勿将权重文件提交到 Git 仓库**），可通过 `--weights` 直接加载并在启动期无损合并为原生线性层（零推理额外开销）：

```bash
python3 scripts/serve_gs1.py \
  --model bigai/GS1-4B \
  --weights /path/to/best_trainable_state.pt \
  --served-model-name bigai/GS1-4B-kaogong \
  --cpu-vision \
  --host 127.0.0.1 \
  --port 8000
```

如需跨主机访问或公网反代，建议显式设置 `--api-key` 并在反代层启用 HTTPS：

```bash
GS1_API_KEY="replace-with-strong-random-token" \
python3 scripts/serve_gs1.py --model bigai/GS1-4B --host 0.0.0.0 --port 8000
```

> 也可直接使用官方 `bigai-nlco/GS1` 仓库提供的 `gs1 serve` 命令启动兼容 `/v1/systemone` 的服务。

## 在栗知自习室中接入

### 方式 1：通过超级管理员面板配置（推荐）

1. 登录 `/#admin`，进入「模型配置 → JEV 决策模型」。
2. 在「服务预设」下拉选择 **「BIGAI GS1（本地 / 自托管）」**，表单会自动填入：
   - 服务地址：`http://127.0.0.1:8000/v1`（若容器化部署，请改为后端容器可访问的地址，例如 `http://host.docker.internal:8000/v1` 或独立服务名）
   - 模型名称：`bigai/GS1-4B`（如自定义了 `--served-model-name`，同步修改）
   - 服务需要 API Key：取消勾选（若服务端设置了 `--api-key`，请保持勾选并填写对应密钥）
   - 支持图片输入：若服务端未开启 `--cpu-vision` 且已加载视觉塔，可勾选直接传题图；若纯文本部署，保持不勾选
3. 点击「测试连接」，接口会真实校验 `/v1/systemone` 返回的选择结果、概率分布和置信度。
4. 点击「保存模型配置」，回到「开始练习 → JEV 决策模型」即可实时对战。

### 方式 2：通过环境变量首次初始化

在数据库尚未初始化模型配置时，可在 `.env` / `.env.stack` 中写入：

```dotenv
JEV_BASE_URL=http://127.0.0.1:8000/v1
JEV_MODEL=bigai/GS1-4B
JEV_ENABLED=true
JEV_AUTH_REQUIRED=false
JEV_VISION=false
JEV_TIMEOUT_MS=45000
```

## 考公行测微调基准参考

在 705 道严格去重的中文公务员行测四选一验证集（汇总自 `LogiQA-zh` 300 题、`ANGO-S1` 353 题、`C-Eval` 公务员子集 52 题，均排除原训练样本重叠）上，使用 BIGAI 官方 `NLL + Multiclass Brier Score` 校准损失微调后的实测结果如下：

| 模型配置 | 综合准确率 | LogiQA-zh | ANGO-S1 | C-Eval civil | ECE（校准误差） | 单题 P50 延迟 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `bigai/GS1-2B`（微调前） | 62.27% | 64.00% | 58.92% | 75.00% | 0.0230 | — |
| `bigai/GS1-2B`（3.2k 题微调，T4） | 63.12% | 65.33% | 59.21% | 76.92% | 0.0362 | 385.15 ms |
| `bigai/GS1-4B`（微调前） | 73.19% | 78.33% | 68.56% | 75.00% | 0.0490 | — |
| `bigai/GS1-4B`（14.9k 题微调，L4） | **74.18%** | **80.67%** | **68.84%** | 73.08% | **0.0352** | **158.93 ms** |

其中微调后的 `bigai/GS1-4B` 概率校准良好（ECE 降至 `0.0352`）：在置信度阈值 `>= 0.70` 时覆盖 `59.86%` 题目且准确率达到 `91.23%`，在 `>= 0.80` 时覆盖 `53.76%` 且准确率达到 `92.61%`，适合用于对战展示直观的选项概率分布。
