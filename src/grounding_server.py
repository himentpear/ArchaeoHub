"""Local source-image object detection through a standard inference endpoint."""
import base64
import binascii
import io
import json
import threading
import time
import uuid

from fastapi import FastAPI, HTTPException
from jsonschema import ValidationError, validate
from PIL import Image

MODEL_NAME = 'grounding-dino-tiny'


def decode_request(payload):
    if payload.get('model') != MODEL_NAME:
        raise HTTPException(404, 'Unknown grounding model')
    messages = payload.get('messages')
    if not isinstance(messages, list):
        raise HTTPException(400, 'messages must be an array')
    images, prompts = [], []
    for message in messages:
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, str):
            prompts.append(content)
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get('type') == 'text' and isinstance(part.get('text'), str):
                prompts.append(part['text'])
            elif part.get('type') == 'image_url':
                images.append(part.get('image_url', {}).get('url'))
    if len(images) != 1 or not isinstance(images[0], str) or not images[0].startswith('data:image/'):
        raise HTTPException(400, 'One base64 source image is required')
    prompt = ' '.join(prompts).strip()
    if not prompt or len(prompt) > 1000 or len(images[0]) > 32_000_000:
        raise HTTPException(400, 'Invalid grounding prompt or image size')
    try:
        encoded = images[0].split(';base64,', 1)[1]
        image = Image.open(io.BytesIO(base64.b64decode(encoded, validate=True)))
        if image.width * image.height > 40_000_000:
            raise ValueError('Image dimensions exceed the supported limit')
        image = image.convert('RGB')
    except (IndexError, ValueError, OSError, binascii.Error) as error:
        raise HTTPException(400, 'Invalid source image') from error
    threshold = payload.get('box_threshold', .25)
    if type(threshold) not in {int, float} or not .05 <= threshold <= .9:
        raise HTTPException(400, 'Invalid detection threshold')
    return image, prompt.lower().rstrip('.') + '.', threshold


def make_app(directory, *, threads=4):
    import torch
    from torchvision.ops import nms
    from transformers import AutoModelForZeroShotObjectDetection, AutoProcessor

    torch.set_num_threads(threads)
    processor = AutoProcessor.from_pretrained(directory, local_files_only=True)
    model = AutoModelForZeroShotObjectDetection.from_pretrained(directory, local_files_only=True)
    model.eval()
    identity = json.loads((directory / 'identity.json').read_text(encoding='utf8'))
    lock = threading.Lock()
    app = FastAPI()

    @app.get('/health')
    def health():
        return {'status': 'ok', 'model': MODEL_NAME, 'device': 'cpu', **identity}

    @app.get('/v1/models')
    def models():
        return {'object': 'list', 'data': [{'id': MODEL_NAME, 'object': 'model', 'owned_by': 'local'}]}

    @app.post('/v1/chat/completions')
    def complete(payload: dict):
        image, prompt, threshold = decode_request(payload)
        with lock, torch.inference_mode():
            inputs = processor(images=image, text=prompt, return_tensors='pt')
            outputs = model(**inputs)
            result = processor.post_process_grounded_object_detection(
                outputs, inputs.input_ids, threshold=threshold, text_threshold=min(.2, threshold),
                target_sizes=[(image.height, image.width)],
            )[0]
        boxes, scores = result['boxes'], result['scores']
        labels = result.get('text_labels', result.get('labels', []))
        selected = nms(boxes, scores, .45).tolist()[:50]
        regions = []
        for index in selected:
            label = str(labels[index]).strip()
            if not label:
                continue
            box = boxes[index].tolist()
            normalized = [max(0, min(1000, round(value / size * 1000)))
                          for value, size in zip(box, [image.width, image.height, image.width, image.height])]
            if normalized[2] <= normalized[0] or normalized[3] <= normalized[1]:
                continue
            regions.append({'label': label, 'bbox': normalized, 'score': round(scores[index].item(), 4)})
        value = {'regions': regions}
        response_format = payload.get('response_format', {})
        schema = response_format.get('json_schema', {}).get('schema') or response_format.get('schema')
        if schema:
            try:
                validate(value, schema)
            except ValidationError as error:
                raise HTTPException(400, 'Requested schema is incompatible with grounding output') from error
        return {'id': 'grounding-' + uuid.uuid4().hex, 'object': 'chat.completion',
                'created': int(time.time()), 'model': MODEL_NAME,
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': json.dumps(value)}}],
                'model_identity': identity}

    return app
