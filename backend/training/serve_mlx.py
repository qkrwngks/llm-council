"""Serve a completed local MLX adapter with its exact base snapshot."""
import argparse
import json
import os
import sys
from pathlib import Path


def server_command(run, port=8080):
    run = Path(run).resolve()
    manifest = json.loads((run / 'training_manifest.json').read_text())
    if manifest.get('status') != 'completed' or manifest.get('device', {}).get('backend') != 'Metal GPU':
        raise ValueError('완료된 MLX 학습 결과를 지정하세요. GPU smoke test는 학습 모델이 아닙니다.')
    base = Path(manifest['config']['model'])
    adapter = run / 'adapter'
    if not base.is_dir() or not (adapter / 'adapters.safetensors').is_file():
        raise ValueError('베이스 모델 캐시 또는 어댑터 파일이 없습니다.')
    if not 1024 <= port <= 65535:
        raise ValueError('port는 1024~65535여야 합니다.')
    return [sys.executable, '-m', 'mlx_lm', 'server', '--model', str(base),
            '--adapter-path', str(adapter), '--host', '127.0.0.1', '--port', str(port)]


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', required=True)
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    command = server_command(args.run, args.port)
    print(f'Council 설정: MATH_MODEL_BASE_URL=http://127.0.0.1:{args.port}/v1, MATH_MODEL_NAME=default_model', flush=True)
    os.execv(sys.executable, command)
