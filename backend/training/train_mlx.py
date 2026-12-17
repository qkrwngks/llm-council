"""Apple Silicon QLoRA runner; keeps dataset validation independent of MLX."""
import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

try:
    from .early_stopping import EarlyStop, ValidationStopper
    from .train_lora import load_dataset_files
except ImportError:
    from early_stopping import EarlyStop, ValidationStopper
    from train_lora import load_dataset_files

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = 'mlx-community/Qwen2.5-1.5B-Instruct-4bit'


def convert_rows(rows):
    """MLX chat format: only the last assistant message is a training target."""
    converted = []
    for row in rows:
        prompt, completion = row['prompt'], row['completion']
        if len(completion) != 1 or completion[0]['role'] != 'assistant':
            raise ValueError('마지막 assistant 응답 하나만 학습 대상으로 사용할 수 있습니다.')
        if not prompt or prompt[-1]['role'] != 'user':
            raise ValueError('학습 프롬프트는 user 메시지로 끝나야 합니다.')
        converted.append({'messages': prompt + completion})
    return converted


def make_config(args, output):
    if args.batch_size not in (1, 2, 4) or args.max_length not in (512, 1024, 2048, 4096):
        raise ValueError('지원하지 않는 batch-size 또는 max-length입니다.')
    if args.steps < 1 or args.accumulation < 1 or args.steps % args.accumulation:
        raise ValueError('steps는 accumulation의 양의 배수여야 합니다.')
    if args.rank not in (4, 8, 16) or args.layers == 0 or args.layers < -1 or args.learning_rate <= 0:
        raise ValueError('LoRA 설정을 확인하세요.')
    if args.eval_every < 1 or args.patience < 0 or args.min_delta < 0:
        raise ValueError('Invalid early stopping settings')
    return {'model': args.model, 'train': True, 'fine_tune_type': 'lora',
            'optimizer': 'adam', 'optimizer_config': {'adam': {}},
            'data': str(output / 'mlx-data'), 'seed': args.seed,
            'num_layers': args.layers, 'batch_size': args.batch_size, 'iters': args.steps,
            'val_batches': -1, 'learning_rate': args.learning_rate,
            'steps_per_report': min(5, args.steps), 'steps_per_eval': min(args.eval_every, args.steps),
            'save_every': min(50, args.steps), 'adapter_path': str(output / 'adapter'),
            'resume_adapter_file': None, 'max_seq_length': args.max_length,
            'grad_checkpoint': args.grad_checkpoint, 'grad_accumulation_steps': args.accumulation,
            'lr_schedule': None, 'lora_parameters': {'rank': args.rank, 'scale': args.rank * 2., 'dropout': 0.},
            'mask_prompt': True, 'test': False, 'report_to': None, 'project_name': None,
            'trust_remote_code': False}


def memory_limit(device, requested_gib):
    # Reserve at least 6 GiB for macOS and the user's other apps on a 16-GiB Mac.
    ceiling = min(device['max_recommended_working_set_size'], device['memory_size'] - 6 * 1024**3)
    requested = int(requested_gib * 1024**3)
    if requested <= 0 or requested > ceiling:
        raise ValueError(f'메모리 한도는 0보다 크고 {ceiling / 1024**3:.1f} GiB 이하여야 합니다.')
    return requested


def gpu_setup(gib=8):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise RuntimeError('Apple Silicon Mac에서 arm64 Python으로 실행하세요.')
    try:
        import mlx.core as mx
    except ImportError as exc:
        raise RuntimeError('MLX 환경 또는 Metal GPU 접근이 필요합니다. .venv-mlx에서 실행하세요. 샌드박스에서는 GPU 권한이 필요할 수 있습니다.') from exc
    if not mx.metal.is_available():
        raise RuntimeError('Metal GPU를 사용할 수 없습니다.')
    mx.set_default_device(mx.gpu)
    device = mx.device_info()
    limit = memory_limit(device, gib)
    mx.set_memory_limit(limit)
    mx.set_cache_limit(min(512 * 1024**2, limit // 8))
    return mx, {**device, 'allocation_limit_bytes': limit, 'backend': 'Metal GPU'}


def versions():
    return {p: importlib.metadata.version(p) for p in ('mlx', 'mlx-metal', 'mlx-lm', 'transformers')}


def check_lengths(dataset, limit):
    lengths = []
    for i in range(len(dataset)):
        tokens, offset = dataset.process(dataset[i])
        if len(tokens) > limit:
            raise ValueError(f'행 {i}: {len(tokens)} tokens > {limit}. 증명을 자르지 않습니다. max-length를 늘리거나 데이터를 정리하세요.')
        if not 0 < offset < len(tokens):
            raise ValueError(f'행 {i}: 응답 토큰 마스크가 비었습니다.')
        lengths.append(len(tokens))
    return {'min': min(lengths), 'max': max(lengths), 'mean': sum(lengths) / len(lengths)}


def run_training(args):
    if not args.data or not args.output:
        raise ValueError('--data와 --output을 지정하세요.')
    rows, manifest = load_dataset_files(args.data)
    output = Path(args.output).resolve()
    config = make_config(args, output)
    converted = {name: convert_rows(items) for name, items in rows.items()}
    if any(len(v) < args.batch_size for v in converted.values()):
        raise ValueError('각 데이터 분할의 예제 수가 batch-size 이상이어야 합니다.')
    if args.check_only:
        print(json.dumps({'status': 'data_checked', 'counts': manifest['counts'], 'config': config}, ensure_ascii=False, indent=2))
        return
    if output.exists():
        raise ValueError('덮어쓰기를 막기 위해 새 출력 디렉터리를 지정하세요.')
    mx, device = gpu_setup(args.memory_gib)
    # Store model cache inside the project; never alter system GPU memory settings.
    os.environ.setdefault('HF_HOME', str(ROOT / '.cache' / 'huggingface'))
    from mlx_lm.utils import load
    from mlx_lm.lora import train_model
    from mlx_lm.tuner.datasets import ChatDataset
    from mlx_lm.tuner.callbacks import TrainingCallback
    from huggingface_hub import snapshot_download

    output.mkdir(parents=True)
    runtime = {'status': 'loading', 'device': device, 'versions': versions(), 'config': config,
               'dataset_manifest_sha256': hashlib.sha256((Path(args.data) / 'manifest.json').read_bytes()).hexdigest(),
               'base_model': args.model, 'requested_revision': args.revision, 'started_at': time.time()}
    def save():
        (output / 'training_manifest.json').write_text(json.dumps(runtime, ensure_ascii=False, indent=2))
    stopper = ValidationStopper(args.patience, args.min_delta)
    runtime['early_stopping'] = {'patience': args.patience, 'min_delta': args.min_delta, 'eval_every': args.eval_every}
    class Recorder(TrainingCallback):
        def record(self, kind, info):
            with (output / 'metrics.jsonl').open('a') as stream:
                stream.write(json.dumps({'kind': kind, **info}) + '\n')
            runtime['last_' + kind] = info
            save()
        def on_train_loss_report(self, info):
            self.record('train', info)
        def on_val_loss_report(self, info):
            self.record('validation', info)
            if args.patience:
                improved, stop = stopper.observe(info['val_loss'], info['iteration'])
                if improved:
                    from mlx.utils import tree_flatten
                    mx.save_safetensors(str(output / 'adapter' / 'best_adapters.safetensors'), dict(tree_flatten(model.trainable_parameters())))
                runtime['early_stopping'].update(best_loss=stopper.best_loss, best_iteration=stopper.best_iteration, stale=stopper.stale)
                save()
                if stop:
                    raise EarlyStop('Validation loss did not improve')
    save()
    try:
        if Path(args.model).is_dir():
            model_path = str(Path(args.model).resolve())
            runtime['resolved_revision'] = 'local-files'
        else:
            model_path = snapshot_download(args.model, revision=args.revision,
                                           allow_patterns=['*.json', '*.safetensors', '*.model', '*.tiktoken', '*.txt', '*.jinja'])
            runtime['resolved_revision'] = Path(model_path).name
        # Pin the actual snapshot in adapter config so serving uses identical weights.
        config['model'] = model_path
        model, tokenizer, model_config = load(model_path, return_config=True, tokenizer_config={'trust_remote_code': False}, trust_remote_code=False)
        quant = model_config.get('quantization', model_config.get('quantization_config', {}))
        if quant.get('bits') != 4:
            raise ValueError('이 Mac 기본 학습 경로는 MLX 4-bit 모델을 요구합니다.')
        runtime['quantization'] = quant
        data = {name: ChatDataset(items, tokenizer, mask_prompt=True) for name, items in converted.items()}
        runtime['sequence_lengths'] = {name: check_lengths(ds, args.max_length) for name, ds in data.items()}
        data_dir = output / 'mlx-data'; data_dir.mkdir()
        for name, items in converted.items():
            filename = 'valid.jsonl' if name == 'validation' else 'train.jsonl'
            (data_dir / filename).write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in items))
        (output / 'mlx-config.json').write_text(json.dumps(config, indent=2))
        runtime['status'] = 'training'; save()
        mx.reset_peak_memory()
        import numpy as np
        np.random.seed(args.seed)
        try:
            train_model(SimpleNamespace(**config), model, data['train'], data['validation'], Recorder())
        except EarlyStop:
            runtime['early_stopping']['triggered'] = True
        if args.patience:
            import shutil
            best = output / 'adapter' / 'best_adapters.safetensors'
            shutil.copyfile(best, output / 'adapter' / 'adapters.safetensors')
            runtime['early_stopping']['restored_best'] = True
        if not (output / 'adapter' / 'adapters.safetensors').is_file():
            raise RuntimeError('어댑터 파일이 저장되지 않았습니다.')
        runtime['status'] = 'completed'
    except BaseException as exc:
        runtime.update(status='interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed', error=str(exc))
        raise
    finally:
        runtime.update(finished_at=time.time(), peak_gpu_bytes=mx.get_peak_memory())
        save()
    print('Mac GPU 학습 완료. 실제 Lean 성공률을 비교한 뒤 어댑터를 채택하세요.')


def smoke_test(output):
    """Synthetic tiny random model only: GPU/QLoRA/checkpoint plumbing, not math training."""
    mx, device = gpu_setup(2)
    import mlx.nn as nn
    from mlx.utils import tree_flatten
    from mlx_lm.models.qwen2 import Model, ModelArgs
    from mlx_lm.lora import train_model
    mx.random.seed(42)
    model = Model(ModelArgs(model_type='qwen2', hidden_size=64, num_hidden_layers=2,
                            intermediate_size=128, num_attention_heads=4, num_key_value_heads=2,
                            rms_norm_eps=1e-6, vocab_size=128))
    nn.quantize(model, group_size=32, bits=4)
    class SyntheticDataset:
        def __len__(self): return 4
        def __getitem__(self, i): return (list(range(1 + i, 33 + i)), 8)
        def process(self, row): return row
    sample = mx.array([list(range(1, 33))])
    before = model(sample); mx.eval(before)
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix='council-mlx-smoke-') as directory:
        args = parser().parse_args(['--steps', '4', '--accumulation', '2', '--layers', '2', '--rank', '4', '--max-length', '512'])
        config = make_config(args, Path(directory))
        config['steps_per_report'] = 1
        config['learning_rate'] = 1e-3
        train_model(SimpleNamespace(**config), model, SyntheticDataset(), SyntheticDataset())
        after = model(sample); mx.eval(after)
        delta = mx.max(mx.abs(before - after)).item()
        if not math.isfinite(delta) or delta <= 0:
            raise RuntimeError('GPU 학습 후 파라미터 변화가 확인되지 않았습니다.')
        adapter = Path(directory) / 'adapter' / 'adapters.safetensors'
        saved = mx.load(str(adapter)); mx.eval(saved)
        if not saved or not any('lora' in key for key in saved):
            raise RuntimeError('LoRA 체크포인트가 비어 있습니다.')
        model.load_weights(str(adapter), strict=False)
        restored = model(sample); mx.eval(restored)
        if not mx.allclose(restored, after).item():
            raise RuntimeError('어댑터 다시 읽기 검사가 실패했습니다.')
        result = {'status': 'passed', 'scope': 'synthetic_gpu_qlora_smoke_not_math_training',
                  'device': device, 'versions': versions(), 'steps': 4, 'quantization_bits': 4,
                  'trainable_parameters': sum(v.size for _, v in tree_flatten(model.trainable_parameters())),
                  'output_delta': delta, 'peak_gpu_bytes': mx.get_peak_memory(),
                  'elapsed_seconds': round(time.monotonic() - start, 3), 'adapter_reload': 'passed'}
    if output:
        target = Path(output); target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


def parser():
    p = argparse.ArgumentParser(description='Council Apple Silicon GPU training')
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--doctor', action='store_true')
    modes.add_argument('--smoke-test', action='store_true')
    modes.add_argument('--check-only', action='store_true')
    p.add_argument('--data')
    p.add_argument('--output')
    p.add_argument('--model', default=DEFAULT_MODEL)
    p.add_argument('--revision', default='main')
    p.add_argument('--batch-size', type=int, default=1)
    p.add_argument('--accumulation', type=int, default=4)
    p.add_argument('--max-length', type=int, default=2048)
    p.add_argument('--steps', type=int, default=100)
    p.add_argument('--layers', type=int, default=16)
    p.add_argument('--rank', type=int, default=8)
    p.add_argument('--learning-rate', type=float, default=1e-5)
    p.add_argument('--memory-gib', type=float, default=8)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--eval-every', type=int, default=50)
    p.add_argument('--patience', type=int, default=0, help='0 disables validation-based early stopping')
    p.add_argument('--min-delta', type=float, default=0.01)
    p.add_argument('--grad-checkpoint', action=argparse.BooleanOptionalAction, default=True)
    return p


if __name__ == '__main__':
    args = parser().parse_args()
    if args.doctor:
        _, device = gpu_setup(args.memory_gib)
        print(json.dumps({'device': device, 'versions': versions()}, indent=2))
    elif args.smoke_test:
        smoke_test(args.output)
    else:
        run_training(args)
