"""Download the pinned official Grounding DINO model into the local runtime."""
import hashlib
import json
from pathlib import Path

from huggingface_hub import snapshot_download

REPOSITORY = 'IDEA-Research/grounding-dino-tiny'
REVISION = 'a2bb814dd30d776dcf7e30523b00659f4f141c71'
ROOT = Path(__file__).resolve().parents[1]


def main():
    directory = ROOT / 'data/processed/models/grounding-dino-tiny'
    snapshot_download(REPOSITORY, revision=REVISION, local_dir=directory,
                      allow_patterns=['*.json', '*.txt', '*.safetensors', 'README.md'])
    weights = directory / 'model.safetensors'
    with weights.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    identity = {'repository': REPOSITORY, 'revision': REVISION, 'sha256': digest, 'license': 'Apache-2.0'}
    (directory / 'identity.json').write_text(json.dumps(identity, indent=2) + '\n', encoding='utf8')
    print(json.dumps(identity), flush=True)


if __name__ == '__main__':
    main()
