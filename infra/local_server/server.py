"""
infra/local_server/server.py

Локальный SD-сервер (бывшая ячейка 3 sd-deforum.ipynb).
Тот же API, что ждёт sd_matcher.py: POST /generate, GET /download/{shot_id}.
Запускается как systemd-сервис на машине oasis, без Jupyter и без SSH-туннеля —
приложение стучится напрямую в http://127.0.0.1:8766.
"""
import os
import math
import time
import hashlib
import threading
import logging
from pathlib import Path

import numpy as np
import cv2
import torch
import imageio
from PIL import Image
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from diffusers import (
    StableDiffusionImg2ImgPipeline,
    StableDiffusionPipeline,
    EulerAncestralDiscreteScheduler,
    LCMScheduler,
)
import uvicorn

logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger(__name__)

# ── Пути — по конвенции проекта (config/paths.py) ──────────────────
VIDEO_STUDIO_HOME = os.environ.get(
    "VIDEO_STUDIO_HOME",
    os.path.join(os.path.expanduser("~"), "video_studio_home"),
)
MODEL_PATH = os.path.join(VIDEO_STUDIO_HOME, "models_cache", "RealisticVision_V51.safetensors")
OUTPUT_DIR = Path(VIDEO_STUDIO_HOME) / "output" / "sd_generated"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

PORT = int(os.environ.get("SD_SERVER_PORT", "8766"))

SD_STEPS = 6
SD_STRENGTH = 0.65
SD_STRENGTH_DECAY = 0.55
SD_CFG = 1.5
DIFFUSION_CADENCE = 1
FPS = 24

NEGATIVE_PROMPT = (
    "blurry, lowres, watermark, text, logo, duplicate, bad anatomy, "
    "deformed, ugly, disfigured, out of frame, cropped, jpeg artifacts"
)

KB_ZOOM_MAX = 3.0   # масштаб к концу статичного шота — "проваливание" в деталь, без колебаний
KB_PAN_FRAC = 0.15

# ── Загрузка модели ──────────────────────────────────────────────
log.info(f"Загружаю модель на {DEVICE}: {MODEL_PATH}")
if not os.path.exists(MODEL_PATH):
    raise FileNotFoundError(f"Модель не найдена: {MODEL_PATH}")

pipe_txt2img = StableDiffusionPipeline.from_single_file(
    MODEL_PATH,
    torch_dtype=torch.float16 if DEVICE == "cuda" else torch.float32,
    safety_checker=None,
).to(DEVICE)
pipe_txt2img.scheduler = EulerAncestralDiscreteScheduler.from_config(pipe_txt2img.scheduler.config)
pipe_txt2img.enable_attention_slicing()

pipe_img2img = StableDiffusionImg2ImgPipeline(**pipe_txt2img.components).to(DEVICE)
pipe_img2img.scheduler = EulerAncestralDiscreteScheduler.from_config(pipe_img2img.scheduler.config)
LCM_LORA_PATH = os.path.join(VIDEO_STUDIO_HOME, "models_cache", "lora", "lcm-lora-sdv1-5")

pipe_txt2img.load_lora_weights(LCM_LORA_PATH)
pipe_txt2img.fuse_lora()
pipe_txt2img.scheduler = LCMScheduler.from_config(pipe_txt2img.scheduler.config)

pipe_img2img.load_lora_weights(LCM_LORA_PATH)
pipe_img2img.fuse_lora()
pipe_img2img.scheduler = LCMScheduler.from_config(pipe_img2img.scheduler.config)

log.info("LCM-LoRA подключена.")
log.info("Модель загружена.")

def match_color_lab(src_rgb, ref_rgb):
    src = cv2.cvtColor(src_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    ref = cv2.cvtColor(ref_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    for ch in range(3):
        s_mean, s_std = src[:, :, ch].mean(), src[:, :, ch].std() + 1e-6
        r_mean, r_std = ref[:, :, ch].mean(), ref[:, :, ch].std() + 1e-6
        src[:, :, ch] = (src[:, :, ch] - s_mean) / s_std * r_std + r_mean
    return cv2.cvtColor(np.clip(src, 0, 255).astype(np.uint8), cv2.COLOR_LAB2RGB)

OPPOSITE_MOVE = {
    'zoom_in': 'zoom_out', 'zoom_out': 'zoom_in',
    'pan_right': 'pan_left', 'pan_left': 'pan_right',
    'pan_up': 'pan_down', 'pan_down': 'pan_up',
}

def get_opposite_move(move):
    return OPPOSITE_MOVE.get(move, 'zoom_in')

def apply_kb_frame(img, frame_idx, total, move):
    H, W = img.shape[:2]
    t = frame_idx / max(total - 1, 1)
    if move in ('zoom_in', 'zoom_out'):
        # Монотонный зум с ease-in-out (smoothstep) — БЕЗ синусоидальной модуляции,
        # которая создавала заметное дрожание/пульсацию кадра (была перенесена
        # из Deforum-экспериментов, см. deforum_settings_vd.txt).
        eased = t * t * (3 - 2 * t)
        if move == 'zoom_in':
            scale = 1.0 + (KB_ZOOM_MAX - 1.0) * eased
        else:
            scale = KB_ZOOM_MAX - (KB_ZOOM_MAX - 1.0) * eased
        nW, nH = max(int(W / scale), 32), max(int(H / scale), 32)
        x1, y1 = (W - nW) // 2, (H - nH) // 2
        return cv2.resize(img[y1:y1+nH, x1:x1+nW], (W, H), interpolation=cv2.INTER_LANCZOS4)
    elif move in ('pan_right', 'pan_left'):
        ms = int(W * KB_PAN_FRAC); sh = int(t * ms) * (1 if move == 'pan_right' else -1)
        p = cv2.copyMakeBorder(img, 0, 0, ms, ms, cv2.BORDER_REFLECT_101)
        return p[:, ms + sh: ms + sh + W]
    elif move in ('pan_up', 'pan_down'):
        ms = int(H * KB_PAN_FRAC); sh = int(t * ms) * (1 if move == 'pan_down' else -1)
        p = cv2.copyMakeBorder(img, ms, ms, 0, 0, cv2.BORDER_REFLECT_101)
        return p[ms + sh: ms + sh + H, :]
    return img

def generate_ken_burns(image, duration, fps, move):
    total = max(int(duration * fps), 1)
    arr = np.array(image.convert('RGB'))
    return [apply_kb_frame(arr, i, total, move) for i in range(total)]

def generate_dynamic(prompt, init_image, duration, fps, width, height):
    total = max(int(duration * fps), 1)
    frames = []
    first = pipe_img2img(
        prompt=prompt, negative_prompt=NEGATIVE_PROMPT,
        image=init_image.resize((width, height)),
        strength=SD_STRENGTH, num_inference_steps=SD_STEPS, guidance_scale=SD_CFG,
    ).images[0]
    prev_frame = np.array(first.convert('RGB'))
    ref_frame = prev_frame.copy()
    frames.append(prev_frame)
    for i in range(1, total):
        if i % DIFFUSION_CADENCE == 0:
            decay = min(i / 25.0, 1.0)
            strength = SD_STRENGTH - (SD_STRENGTH - SD_STRENGTH_DECAY) * decay
            new = pipe_img2img(
                prompt=prompt, negative_prompt=NEGATIVE_PROMPT,
                image=Image.fromarray(prev_frame),
                strength=strength, num_inference_steps=SD_STEPS, guidance_scale=SD_CFG,
            ).images[0]
            new_frame = match_color_lab(np.array(new.convert('RGB')), ref_frame)
            prev_frame = new_frame
        frames.append(prev_frame)
    return frames

_DYNAMIC_KW = [
    'взрыв', 'бег', 'прыжок', 'бой', 'толпа', 'движени', 'летит', 'падает',
    'explosion', 'running', 'fight', 'crowd', 'flying', 'falling',
    'chase', 'battle', 'march', 'wave', 'storm',
]
_STATIC_KW = [
    'стол', 'полка', 'здание', 'портрет', 'карта', 'рукопись', 'документ',
    'архив', 'руин', 'пейзаж', 'горизонт', 'закат', 'рассвет', 'улица',
    'table', 'shelf', 'building', 'portrait', 'map', 'manuscript', 'document',
    'archive', 'ruin', 'landscape', 'horizon', 'sunset', 'sunrise', 'street',
    'escalator', 'лестниц',
]

def classify_shot(prompt):
    p = prompt.lower()
    for kw in _DYNAMIC_KW:
        if kw in p:
            return 'dynamic'
    for kw in _STATIC_KW:
        if kw in p:
            return 'static'
    return 'static'

app = FastAPI()

class GenerateRequest(BaseModel):
    prompt: str
    duration: float = 3.0
    fps: int = FPS
    width: int = 448
    height: int = 768
    mode: str = 'auto'
    kb_move: str = 'auto'
    prev_move: str = ''

@app.get('/')
def health():
    vram = round(torch.cuda.memory_reserved(0) / 1e9, 1) if torch.cuda.is_available() else 0.0
    return {'status': 'ok', 'device': DEVICE, 'vram_gb': vram}

@app.post('/generate')
def generate(req: GenerateRequest):
    t0 = time.time()
    shot_id = hashlib.md5(f'{req.prompt}{time.time()}'.encode()).hexdigest()[:8]
    mode = req.mode if req.mode != 'auto' else classify_shot(req.prompt)
    log.info(f'[{shot_id}] mode={mode} | {req.width}x{req.height} | {req.duration:.1f}s | {req.prompt[:60]}')

    kb_move = req.kb_move
    if kb_move == 'auto':
        kb_move = get_opposite_move(req.prev_move) if (req.prev_move and mode == 'static') else 'zoom_in'

    seed = int(hashlib.md5(req.prompt.encode()).hexdigest(), 16) % (2 ** 32)
    generator = torch.Generator(DEVICE).manual_seed(seed)

    init_img = pipe_txt2img(
        prompt=req.prompt + ', cinematic, photorealistic, dramatic lighting, film grain',
        negative_prompt=NEGATIVE_PROMPT,
        width=req.width, height=req.height,
        num_inference_steps=SD_STEPS, guidance_scale=SD_CFG,
        generator=generator,
    ).images[0]

    if mode == 'dynamic':
        frames = generate_dynamic(req.prompt, init_img, req.duration, req.fps, req.width, req.height)
    else:
        frames = generate_ken_burns(init_img, req.duration, req.fps, kb_move)

    out_path = OUTPUT_DIR / f'{shot_id}.mp4'
    writer = imageio.get_writer(
        str(out_path), fps=req.fps, codec='libx264', quality=8,
        output_params=['-crf', '18', '-preset', 'fast'],
    )
    for f in frames:
        writer.append_data(f)
    writer.close()

    elapsed = round(time.time() - t0, 1)
    size_mb = round(out_path.stat().st_size / 1e6, 2)
    duration = round(len(frames) / req.fps, 2)
    log.info(f'[OK] {shot_id} | {size_mb} MB | mode={mode} | kb_move={kb_move} | {elapsed}s')

    return {
        'shot_id': shot_id, 'mode': mode, 'kb_move': kb_move,
        'duration': duration, 'size_mb': size_mb, 'elapsed': elapsed,
    }

@app.get('/download/{shot_id}')
def download(shot_id: str):
    path = OUTPUT_DIR / f'{shot_id}.mp4'
    if not path.exists():
        raise HTTPException(404, 'not found')
    return FileResponse(str(path), media_type='video/mp4', filename=f'{shot_id}.mp4')

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=PORT, log_level='info')
