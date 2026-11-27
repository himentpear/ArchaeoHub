"""Serve local visual grounding using the OpenAI chat-completions envelope."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, default=Path('data/processed/models/grounding-dino-tiny'))
    parser.add_argument('--port', type=int, default=18083)
    parser.add_argument('--threads', type=int, default=4)
    args = parser.parse_args()
    import uvicorn
    from src.grounding_server import make_app

    app = make_app(args.model.resolve(), threads=args.threads)
    uvicorn.run(app, host='127.0.0.1', port=args.port)


if __name__ == '__main__':
    main()
