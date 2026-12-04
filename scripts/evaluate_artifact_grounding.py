"""Score grounding candidates against hand-marked source-image boxes."""

import argparse
import json
import sys
import time
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.artifact_grounding import grounding_endpoint, grounding_profile, intersection_over_union, locate_candidates
from src.settings import load_settings


def evaluate(candidates, annotations, minimum_iou):
    edges = [
        sorted(
            (tag for tag, box in annotations.items()
             if intersection_over_union(candidate['xywh'], box) >= minimum_iou),
            key=lambda tag: intersection_over_union(candidate['xywh'], annotations[tag]),
            reverse=True,
        )
        for candidate in candidates
    ]
    matches = {}

    def assign(index, visited):
        for tag in edges[index]:
            if tag in visited:
                continue
            visited.add(tag)
            if tag not in matches or assign(matches[tag], visited):
                matches[tag] = index
                return True
        return False

    for index in range(len(candidates)):
        assign(index, set())
    matched = set(matches.values())
    return {
        'matched': len(matches), 'targets': len(annotations), 'candidates': len(candidates),
        'missed': sorted(annotations.keys() - matches.keys()),
        'unmatched': [candidate for index, candidate in enumerate(candidates) if index not in matched],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('annotations', type=Path, help='JSON array of image, optional size, scope and named xywh boxes')
    parser.add_argument('--profiles', nargs='+', default=['baseline', 'lower', 'line', 'tiled', 'recall'])
    parser.add_argument('--iou', type=float, default=.5)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not 0 < args.iou <= 1:
        parser.error('--iou must be greater than zero and at most 1')
    settings = load_settings()
    endpoint = grounding_endpoint(settings)
    cases = json.loads(args.annotations.read_text(encoding='utf-8'))
    results = []
    for case in cases:
        with Image.open(case['image']) as source:
            image = source.convert('RGB')
        if 'size' in case:
            image = image.resize(tuple(case['size']))
        for name in args.profiles:
            profile = grounding_profile(settings, name)
            started = time.monotonic()
            candidates = locate_candidates(endpoint, image, case['scope'], profile)
            result = {'case': case['name'], 'profile': profile, 'iou': args.iou,
                      'seconds': round(time.monotonic() - started, 2),
                      **evaluate(candidates, case['boxes'], args.iou)}
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
    if args.output:
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
