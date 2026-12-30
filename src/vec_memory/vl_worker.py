"""Offline inference subprocess. JSON lines on stdin/stdout, diagnostics on stderr."""

import base64
import io
import json
import sys

import torch
from PIL import Image, ImageOps
from safetensors import safe_open
from transformers import AutoConfig, AutoProcessor, Qwen3VLModel
from transformers.modeling_utils import init_empty_weights, no_init_weights

torch.set_num_threads(6)
path = sys.argv[1]
processor = AutoProcessor.from_pretrained(
    path, local_files_only=True, padding_side="right"
)


class PackedLinear(torch.nn.Module):
    def __init__(self, weight, bias):
        super().__init__()
        data = weight.float()
        scales = data.abs().amax(dim=1).clamp_min(1e-9) / 127
        quantized = torch.quantize_per_channel(
            data, scales, torch.zeros_like(scales, dtype=torch.long), 0, torch.qint8
        )
        self.packed = torch.ops.quantized.linear_prepack(quantized, bias)

    def forward(self, x):
        return torch.ops.quantized.linear_dynamic(x, self.packed, True)


class TokenLookup(torch.nn.Module):
    def __init__(self, weight):
        super().__init__()
        self.weight = torch.nn.Parameter(weight, requires_grad=False)

    def forward(self, ids):
        return torch.nn.functional.embedding(ids, self.weight).float()


def load():
    config = AutoConfig.from_pretrained(path, local_files_only=True)
    with no_init_weights(), init_empty_weights():
        model = Qwen3VLModel(config)
    with safe_open(path + "/model.safetensors", framework="pt", device="cpu") as f:
        for name, layer in list(model.named_modules()):
            prefix = "model." + name + "."
            if isinstance(layer, torch.nn.Linear):
                bias = (
                    f.get_tensor(prefix + "bias").float()
                    if layer.bias is not None
                    else None
                )
                model.set_submodule(
                    name, PackedLinear(f.get_tensor(prefix + "weight"), bias)
                )
            elif name == "language_model.embed_tokens":
                model.set_submodule(name, TokenLookup(f.get_tensor(prefix + "weight")))
            else:
                for key, _ in layer.named_parameters(recurse=False):
                    setattr(
                        layer,
                        key,
                        torch.nn.Parameter(
                            f.get_tensor(prefix + key).float(), requires_grad=False
                        ),
                    )
    return model.eval()


model = load()


@torch.inference_mode()
def embed(req):
    content = []
    image = None
    if req["image"]:
        with Image.open(
            io.BytesIO(base64.b64decode(req["image"], validate=True)),
            formats=("PNG", "JPEG", "WEBP", "GIF"),
        ) as src:
            if src.width * src.height > 16000000:
                raise ValueError("image too large")
            image = ImageOps.exif_transpose(src).convert("RGB")
            image.thumbnail((512, 512))
        content.append({"type": "image"})
    if req["text"]:
        content.append({"type": "text", "text": req["text"]})
    instruction = (
        "Represent the user's input."
        if req["document"]
        else "Retrieve relevant chat messages and images for this query."
    )
    chat = [
        {"role": "system", "content": [{"type": "text", "text": instruction}]},
        {"role": "user", "content": content},
    ]
    text = processor.apply_chat_template(
        chat, tokenize=False, add_generation_prompt=True
    )
    inputs = processor(
        text=[text], images=[image] if image else None, return_tensors="pt"
    )
    if inputs.input_ids.shape[1] > 4096:
        raise ValueError("local token limit")
    hidden = model(**inputs, use_cache=False).last_hidden_state[0, -1].float()
    return torch.nn.functional.normalize(hidden, dim=0).tolist()


for line in sys.stdin.buffer:
    try:
        print(json.dumps({"vector": embed(json.loads(line))}, allow_nan=False))
    except (
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
        KeyError,
        IndexError,
        Image.DecompressionBombError,
    ) as exc:
        print(json.dumps({"error": type(exc).__name__}))
