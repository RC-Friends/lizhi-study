#!/usr/bin/env python3
"""自托管 BIGAI GS1 原生决策服务（兼容 TypeSafe /v1/systemone 协议）。

暴露与栗知自习室 JEV 决策模式完全兼容的 HTTP 接口：
  - GET  /health        服务存活与能力状态
  - GET  /v1/models     当前加载的决策模型列表
  - POST /v1/systemone  执行 Choice / Noul / Score 结构化决策

特性：
  1. 仅使用 Python 标准库提供 HTTP 协议层，延迟加载 PyTorch / Transformers；
  2. 支持直接加载 Hugging Face 原版 bigai/GS1-* 或已合并模型目录；
  3. 支持通过 --weights 加载增量微调权重（含 LoRA + decision_head + attnres_routers）
     并在加载期无损合并为原生 nn.Linear，零推理额外开销；
  4. 支持 --cpu-vision 将视觉塔保留在 CPU，使 GS1-4B 可在 12GB 显存显卡上运行纯文本决策；
  5. 支持 --api-key 启用 Bearer 鉴权（默认本地 127.0.0.1 免密钥启动）。
"""

from __future__ import annotations

import argparse
import hmac
import importlib
import json
import math
import os
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

MAX_BODY_BYTES = 24 * 1024 * 1024
LORA_TARGET_SUFFIXES = (
    "q_proj",
    "k_proj",
    "v_proj",
    "o_proj",
    "gate_proj",
    "up_proj",
    "down_proj",
    "in_proj_qkv",
    "in_proj_z",
    "out_proj",
)


class RequestValidationError(Exception):
    """客户端请求体或参数不符合 System One 协议时抛出。"""

    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST, code: str = "invalid_request"):
        super().__init__(message)
        self.message = message
        self.status = int(status)
        self.code = code


def is_visual_state(state: Any) -> bool:
    """判断 state 是否为包含内联图片的 GS1 原生多模态数组。"""
    return isinstance(state, list) and any(
        isinstance(item, dict) and item.get("type") == "image" for item in state
    )


def _validate_state(state: Any) -> bool:
    """校验 state 类型并在存在图片时验证 GS1 官方图文数组契约。"""
    if not isinstance(state, (str, dict, list)):
        raise RequestValidationError("state 必须为字符串、对象或数组。")
    visual = is_visual_state(state)
    if visual:
        for item in state:
            if not isinstance(item, dict):
                raise RequestValidationError("多模态 state 数组元素必须为对象。")
            kind = item.get("type")
            if kind == "text" and isinstance(item.get("text"), str):
                continue
            if (
                len(item) == 2
                and kind == "image"
                and isinstance(item.get("image"), str)
                and item["image"].startswith("data:image/")
                and ";base64," in item["image"]
            ):
                continue
            raise RequestValidationError(
                "多模态 state 仅允许 {type: 'text', text: string} 或两键内联 base64 图片对象 {type: 'image', image: 'data:image/...;base64,...'}。"
            )
    return visual


def validate_systemone_request(payload: Any) -> tuple[dict[str, Any], bool]:
    """校验 /v1/systemone 请求结构，返回规范化请求与是否包含原生图片输入。"""
    if not isinstance(payload, dict):
        raise RequestValidationError("请求体必须为 JSON 对象。")

    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise RequestValidationError("字段 model 必须为非空字符串。")

    if "state" not in payload:
        raise RequestValidationError("缺少必填字段 state。")
    visual = _validate_state(payload["state"])

    questions = payload.get("questions")
    if not isinstance(questions, dict) or not questions:
        raise RequestValidationError("字段 questions 必须为非空对象。")

    for qid, question in questions.items():
        if not isinstance(qid, str) or not qid:
            raise RequestValidationError("questions 的键必须为非空字符串。")
        if not isinstance(question, dict):
            raise RequestValidationError(f"问题 {qid} 必须为对象。")
        qtype = question.get("type")
        if qtype not in {"choice", "noul", "score"}:
            raise RequestValidationError(f"问题 {qid} 的 type 必须为 choice、noul 或 score。")
        instructions = question.get("instructions")
        if not isinstance(instructions, (str, dict, list)):
            raise RequestValidationError(f"问题 {qid} 缺少有效的 instructions。")
        criteria = question.get("criteria")
        if qtype == "choice":
            if not isinstance(criteria, dict) or not (1 <= len(criteria) <= 255):
                raise RequestValidationError(f"Choice 问题 {qid} 需要 1 至 255 个候选项。")
            for label, desc in criteria.items():
                if not isinstance(label, str) or not label:
                    raise RequestValidationError(f"Choice 问题 {qid} 选项标签必须为非空字符串。")
                if desc is not None and not isinstance(desc, (str, dict, list)):
                    raise RequestValidationError(f"Choice 问题 {qid} 选项描述类型无效。")
        elif qtype == "score":
            if not isinstance(criteria, list) or not (2 <= len(criteria) <= 10):
                raise RequestValidationError(f"Score 问题 {qid} 需要 2 至 10 个分档。")
            if any(not isinstance(desc, (str, dict, list)) for desc in criteria):
                raise RequestValidationError(f"Score 问题 {qid} 分档描述类型无效。")
        elif criteria is not None:
            if not isinstance(criteria, dict):
                raise RequestValidationError(f"Noul 问题 {qid} 的 criteria 必须为对象或省略。")
            for key in ("false", "true"):
                if key in criteria and criteria[key] is not None and not isinstance(criteria[key], (str, dict, list)):
                    raise RequestValidationError(f"Noul 问题 {qid} 的 criteria.{key} 类型无效。")

    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RequestValidationError("请求体包含 NaN、Infinity 或不可序列化字段。") from exc

    return payload, visual


def candidate_ids(question: dict[str, Any]) -> list[str]:
    """按协议顺序提取单个决策问题的候选标识列表。"""
    qtype = question["type"]
    if qtype == "choice":
        return list(question["criteria"].keys())
    if qtype == "noul":
        return ["false", "true"]
    return [str(index) for index in range(len(question["criteria"]))]


def normalize_probabilities(probabilities: list[float]) -> list[float]:
    """校验并归一化概率分布，保证有限、非负且总和严格为 1。"""
    if not probabilities:
        raise ValueError("概率分布不能为空。")
    values = [float(p) for p in probabilities]
    if any(not math.isfinite(v) or v < 0.0 for v in values):
        raise ValueError("概率分布包含非法或负值。")
    total = sum(values)
    if not math.isfinite(total) or total <= 0.0:
        raise ValueError("概率总和必须大于 0。")
    return [v / total for v in values]


def _bounded_confidence(value: float) -> float:
    if not math.isfinite(value) or value < -1e-6 or value > 1.0 + 1e-6:
        raise ValueError("置信度计算结果无效。")
    return max(0.0, min(1.0, value))


def choice_confidence(probabilities: list[float]) -> float:
    """按照 TypeSafe / BIGAI GS1 官方定义计算 Choice 置信度。"""
    count = len(probabilities)
    if count == 1:
        return 1.0
    return _bounded_confidence((max(probabilities) - 1.0 / count) / (1.0 - 1.0 / count))


def score_confidence(probabilities: list[float]) -> float:
    """按照 TypeSafe / BIGAI GS1 官方定义计算 Score 置信度。"""
    count = len(probabilities)
    mode_index = probabilities.index(max(probabilities))
    spread = sum(p * abs(i - mode_index) for i, p in enumerate(probabilities))
    even_spread = sum(abs(i - (count - 1) / 2.0) for i in range(count)) / count
    return _bounded_confidence(max(0.0, 1.0 - spread / even_spread))


def build_answer(question: dict[str, Any], raw_probabilities: list[float]) -> dict[str, Any]:
    """根据问题原语与概率向量构造符合 System One 规范的 answer 对象。"""
    labels = candidate_ids(question)
    probs = normalize_probabilities(raw_probabilities)
    if len(probs) != len(labels):
        raise ValueError("概率数量与候选项数量不一致。")
    mapping = dict(zip(labels, probs))
    qtype = question["type"]
    if qtype == "noul":
        return {"type": "noul", "noul": probs[1]}
    if qtype == "choice":
        chosen = max(mapping, key=mapping.__getitem__)
        return {
            "type": "choice",
            "choice": chosen,
            "probabilities": mapping,
            "confidence": choice_confidence(probs),
        }
    return {
        "type": "score",
        "score": sum(index * prob for index, prob in enumerate(probs)),
        "legend": dict(zip(labels, question["criteria"])),
        "probabilities": mapping,
        "confidence": score_confidence(probs),
    }


def verify_bearer_token(header_value: str | None, expected_api_key: str) -> bool:
    """使用恒定时间比对校验可选的 Bearer API Key。"""
    if not expected_api_key:
        return True
    if not header_value or not header_value.startswith("Bearer "):
        return False
    provided = header_value[7:].strip()
    return bool(provided) and hmac.compare_digest(provided, expected_api_key)


def infer_lora_rank(state_dict: dict[str, Any], fallback_rank: int = 16) -> int:
    """从增量权重字典中的 lora_A 形状自动推断训练时的 LoRA 秩。"""
    for key, tensor in state_dict.items():
        if key.endswith(".lora_A") and hasattr(tensor, "shape") and len(tensor.shape) == 2:
            return int(tensor.shape[0])
    return int(fallback_rank)


class GS1RuntimeEngine:
    """BIGAI GS1 本地推理引擎，支持增量 LoRA 权重无损合并与可选多模态。"""

    def __init__(
        self,
        model_path: str,
        *,
        served_model_name: str = "",
        weights_path: str = "",
        lora_r: int = 0,
        lora_alpha: int = 0,
        device: str = "auto",
        cpu_vision: bool = False,
        local_files_only: bool = False,
    ):
        import torch
        import torch.nn as nn
        from transformers import AutoModel, AutoTokenizer

        self.torch = torch
        self.model_path = model_path
        self.served_model_name = served_model_name or model_path
        self.cpu_vision = bool(cpu_vision)
        self._lock = threading.Lock()

        if device == "auto":
            use_cuda = torch.cuda.is_available()
            self.device = torch.device("cuda" if use_cuda else "cpu")
        else:
            self.device = torch.device(device)
            use_cuda = self.device.type == "cuda"

        native_bf16 = use_cuda and torch.cuda.get_device_capability(self.device)[0] >= 8
        self.amp_dtype = torch.bfloat16 if native_bf16 else (torch.float16 if use_cuda else torch.float32)

        load_kwargs = {"trust_remote_code": True}
        if local_files_only:
            load_kwargs["local_files_only"] = True

        self.tokenizer = AutoTokenizer.from_pretrained(model_path, **load_kwargs)
        self.model = AutoModel.from_pretrained(model_path, **load_kwargs)

        if weights_path:
            self._load_and_merge_weights(nn, weights_path, lora_r=lora_r, lora_alpha=lora_alpha)

        self.processor = None
        has_visual_tower = hasattr(self.model, "visual") and self.model.visual is not None
        self.vision_enabled = has_visual_tower and not self.cpu_vision

        if has_visual_tower:
            if self.cpu_vision:
                # 纯文本部署时将视觉塔留在 CPU，显著节省显存（GS1-4B 可在 12GB 显存运行）
                self.model.visual.to(device="cpu")
            else:
                from transformers import AutoProcessor

                self.processor = AutoProcessor.from_pretrained(model_path, **load_kwargs)
                self.processor.tokenizer = self.tokenizer
                self.model.visual.to(device=self.device, dtype=self.amp_dtype)

        self.model.language_model.to(device=self.device, dtype=self.amp_dtype)
        self.model.decision_head.to(device=self.device, dtype=torch.float32)
        if hasattr(self.model, "calibrator") and self.model.calibrator is not None:
            self.model.calibrator.to(device=self.device)
        if hasattr(self.model.decision_head, "bf16_compute"):
            self.model.decision_head.bf16_compute = bool(native_bf16)
        self.model.eval()

        mod_pkg = sys.modules[self.model.__class__.__module__.rsplit(".", 1)[0]]
        self.compiler_mod = importlib.import_module(f"{mod_pkg.__name__}.compiler")
        self.schema_mod = importlib.import_module(f"{mod_pkg.__name__}.schema")
        self.compiler = self.model.decision_compiler(tokenizer=self.tokenizer, processor=self.processor)
        self.pad_token_id = self.tokenizer.pad_token_id if self.tokenizer.pad_token_id is not None else 0

    def _load_and_merge_weights(self, nn, weights_path: str, *, lora_r: int, lora_alpha: int) -> None:
        """载入微调保存的增量权重，若含 PureLoRA 键则自动注入并无损合并回原生线性层。"""
        torch = self.torch
        state_dict = torch.load(weights_path, map_location="cpu", weights_only=True)
        has_lora = any(key.endswith(".lora_A") for key in state_dict)
        if has_lora:
            rank = lora_r if lora_r > 0 else infer_lora_rank(state_dict)
            alpha = lora_alpha if lora_alpha > 0 else rank * 2
            scale = alpha / float(rank)

            class _MergeableLoRALinear(nn.Module):
                def __init__(self, base: nn.Linear):
                    super().__init__()
                    self.base = base
                    self.lora_A = nn.Parameter(torch.zeros((rank, base.in_features), dtype=torch.float32))
                    self.lora_B = nn.Parameter(torch.zeros((base.out_features, rank), dtype=torch.float32))

                def merge(self) -> nn.Linear:
                    delta = (self.lora_B.float() @ self.lora_A.float()) * scale
                    self.base.weight.data = (self.base.weight.data.float() + delta).to(self.base.weight.dtype)
                    return self.base

            for module in list(self.model.language_model.modules()):
                for child_name, child in list(module.named_children()):
                    if isinstance(child, nn.Linear) and child_name in LORA_TARGET_SUFFIXES:
                        setattr(module, child_name, _MergeableLoRALinear(child))

            _, unexpected = self.model.load_state_dict(state_dict, strict=False)
            if unexpected:
                raise RuntimeError(f"增量权重包含未识别参数键（共 {len(unexpected)} 项），请确认基座模型匹配。")

            for module in list(self.model.language_model.modules()):
                for child_name, child in list(module.named_children()):
                    if isinstance(child, _MergeableLoRALinear):
                        setattr(module, child_name, child.merge())
        else:
            _, unexpected = self.model.load_state_dict(state_dict, strict=False)
            if unexpected:
                raise RuntimeError(f"权重包含未识别参数键（共 {len(unexpected)} 项），请确认基座模型匹配。")

    def decide(self, payload: dict[str, Any], *, visual: bool) -> dict[str, Any]:
        """执行一次单步前向结构化决策，返回标准 System One 响应字典。"""
        if visual and not self.vision_enabled:
            raise RequestValidationError(
                "当前 GS1 服务未启用视觉输入（使用了 --cpu-vision 或模型不含视觉塔）。请移除 --cpu-vision，或在站点管理中关闭“支持图片输入”并改用视觉转写助手。",
                status=HTTPStatus.BAD_REQUEST,
                code="vision_disabled",
            )

        torch = self.torch
        request_obj = self.schema_mod.DecisionRequest.model_validate(payload)
        compiled = self.compiler.compile(request_obj)
        rows = [(compiled.state, branch) for branch in compiled.branches]

        with self._lock, torch.inference_mode():
            with torch.amp.autocast(
                self.device.type,
                dtype=self.amp_dtype,
                enabled=(self.device.type == "cuda"),
            ):
                branch_outputs = self.compiler_mod.branch_logits(
                    self.model, rows, pad_token_id=self.pad_token_id
                )
            logits_by_qid = self.compiler_mod.assemble_logits(compiled, branch_outputs)
            calibrator = getattr(self.model, "calibrator", None)

            answers: dict[str, Any] = {}
            for qid in compiled.question_order:
                logits = logits_by_qid[qid].float()
                probs_tensor = self.schema_mod.probabilities(logits, calibrator=calibrator).p_final
                probs = probs_tensor.detach().cpu().tolist()
                answers[qid] = build_answer(payload["questions"][qid], probs)

        return {
            "model": self.served_model_name,
            "answers": answers,
            "usage": {
                "input_tokens": int(compiled.input_tokens),
                "output_tokens": int(compiled.query_tokens),
            },
        }


class SystemOneHTTPServer(ThreadingHTTPServer):
    """挂载决策回调与服务元数据的多线程 HTTP Server。"""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        served_model_name: str,
        decide_fn: Callable[[dict[str, Any], bool], dict[str, Any]],
        api_key: str = "",
        vision_enabled: bool = False,
        device_label: str = "unknown",
        strict_model_name: bool = False,
    ):
        super().__init__(server_address, SystemOneRequestHandler)
        self.served_model_name = served_model_name
        self.decide_fn = decide_fn
        self.api_key = api_key
        self.vision_enabled = vision_enabled
        self.device_label = device_label
        self.strict_model_name = strict_model_name
        self.started_at = int(time.time())


class SystemOneRequestHandler(BaseHTTPRequestHandler):
    """处理 /health、/v1/models 与 /v1/systemone 请求。"""

    server: SystemOneHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        sys.stderr.write(f"[gs1-server] {self.address_string()} - {format % args}\n")

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def _send_error(self, status: int, message: str, code: str = "error") -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _require_auth(self) -> bool:
        if verify_bearer_token(self.headers.get("Authorization"), self.server.api_key):
            return True
        self._send_error(HTTPStatus.UNAUTHORIZED, "缺少或无效的 API Key。", "unauthorized")
        return False

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "model": self.server.served_model_name,
                    "vision": self.server.vision_enabled,
                    "auth_required": bool(self.server.api_key),
                    "device": self.server.device_label,
                },
            )
            return

        if path == "/v1/models":
            if not self._require_auth():
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": self.server.served_model_name,
                            "object": "model",
                            "created": self.server.started_at,
                            "owned_by": "bigai-gs1",
                        }
                    ],
                },
            )
            return

        self._send_error(HTTPStatus.NOT_FOUND, "接口不存在。", "not_found")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/v1/systemone":
            self._send_error(HTTPStatus.NOT_FOUND, "接口不存在。", "not_found")
            return

        if not self._require_auth():
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error(HTTPStatus.BAD_REQUEST, "Content-Length 头无效。", "invalid_request")
            return
        if length <= 0:
            self._send_error(HTTPStatus.BAD_REQUEST, "请求体不能为空。", "invalid_request")
            return
        if length > MAX_BODY_BYTES:
            self._send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体超过大小上限。", "payload_too_large")
            return

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error(HTTPStatus.BAD_REQUEST, "请求体不是有效的 UTF-8 JSON。", "invalid_json")
            return

        try:
            validated, visual = validate_systemone_request(payload)
            if self.server.strict_model_name and validated["model"] != self.server.served_model_name:
                self._send_error(
                    HTTPStatus.NOT_FOUND,
                    f"未加载请求的模型：{validated['model']}。",
                    "model_not_found",
                )
                return
            response = self.server.decide_fn(validated, visual)
        except RequestValidationError as exc:
            self._send_error(exc.status, exc.message, exc.code)
            return
        except ValueError as exc:
            self._send_error(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc), "validation_error")
            return
        except Exception:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "决策推理执行失败，请查看服务端日志。", "inference_error")
            return

        self._send_json(HTTPStatus.OK, response)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="启动兼容 TypeSafe /v1/systemone 协议的自托管 BIGAI GS1 决策服务。"
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("GS1_MODEL", "bigai/GS1-4B"),
        help="Hugging Face 模型 ID 或本地已合并的 GS1 模型目录（默认 bigai/GS1-4B）",
    )
    parser.add_argument(
        "--served-model-name",
        default=os.environ.get("GS1_SERVED_MODEL_NAME", ""),
        help="对外暴露的模型名称（默认与 --model 相同）",
    )
    parser.add_argument(
        "--weights",
        default=os.environ.get("GS1_WEIGHTS", ""),
        help="可选：考公增量微调权重路径（例如 best_trainable_state.pt），启动时自动无损合并",
    )
    parser.add_argument("--lora-r", type=int, default=0, help="增量权重的 LoRA 秩（0 表示从权重自动推断）")
    parser.add_argument("--lora-alpha", type=int, default=0, help="增量权重的 LoRA alpha（0 表示 2 * lora_r）")
    parser.add_argument("--device", default=os.environ.get("GS1_DEVICE", "auto"), help="运行设备：auto、cuda、cuda:0 或 cpu")
    parser.add_argument(
        "--cpu-vision",
        action="store_true",
        help="将视觉塔保留在 CPU 以节省显存（推荐 12GB 显存跑 GS1-4B 纯文本决策时开启）",
    )
    parser.add_argument("--local-files-only", action="store_true", help="仅从本地缓存加载模型与分词器")
    parser.add_argument("--host", default=os.environ.get("GS1_HOST", "127.0.0.1"), help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GS1_PORT", "8000")), help="监听端口（默认 8000）")
    parser.add_argument(
        "--api-key",
        default=os.environ.get("GS1_API_KEY", ""),
        help="可选：启用 Bearer 鉴权密钥；留空时免密钥访问（建议仅绑定本机回环地址）",
    )
    parser.add_argument(
        "--strict-model-name",
        action="store_true",
        help="严格校验请求中的 model 字段必须等于 --served-model-name",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    if args.weights and not Path(args.weights).is_file():
        raise SystemExit(f"找不到增量权重文件：{args.weights}")

    engine = GS1RuntimeEngine(
        args.model,
        served_model_name=args.served_model_name or args.model,
        weights_path=args.weights,
        lora_r=args.lora_r,
        lora_alpha=args.lora_alpha,
        device=args.device,
        cpu_vision=args.cpu_vision,
        local_files_only=args.local_files_only,
    )
    server = SystemOneHTTPServer(
        (args.host, args.port),
        served_model_name=engine.served_model_name,
        decide_fn=lambda payload, visual: engine.decide(payload, visual=visual),
        api_key=args.api_key,
        vision_enabled=engine.vision_enabled,
        device_label=str(engine.device),
        strict_model_name=args.strict_model_name,
    )
    sys.stderr.write(
        f"[gs1-server] 已启动 http://{args.host}:{args.port}/v1/systemone | "
        f"model={engine.served_model_name} | device={engine.device} | "
        f"vision={'on' if engine.vision_enabled else 'off'} | "
        f"auth={'bearer' if args.api_key else 'none'}\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
