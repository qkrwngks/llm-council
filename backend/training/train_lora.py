"""Optional CUDA LoRA SFT runner. --check-only never downloads models or trains."""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path


def load_dataset_files(directory):
    directory = Path(directory)
    manifest = json.loads((directory / 'manifest.json').read_text())
    if manifest.get('format_version') != 1:
        raise ValueError('지원하지 않는 데이터셋 버전입니다.')
    rows = {}
    for split in ('train', 'validation'):
        filename = split + '.jsonl'
        raw = (directory / filename).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest['files_sha256'][filename]:
            raise ValueError(f'{filename}: 내보내기 이후 변경되어 해시가 일치하지 않습니다.')
        rows[split] = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
        if not rows[split] or len(rows[split]) != manifest['counts'][split]:
            raise ValueError(f'{split}: 데이터가 비었거나 행 수가 일치하지 않습니다.')
        for row in rows[split]:
            if row['metadata']['split'] != split or not row['metadata'].get('source_sha256'):
                raise ValueError('검증 출처 또는 데이터 분할이 잘못되었습니다.')
            answer = json.loads(row['completion'][0]['content'])
            if not isinstance(answer['proof'], str) or not answer['proof'].startswith('by'):
                raise ValueError('잘못된 증명 학습 응답입니다.')
    for key in ('group_id', 'statement_key'):
        train_keys = {r['metadata'][key] for r in rows['train']}
        val_keys = {r['metadata'][key] for r in rows['validation']}
        if train_keys & val_keys:
            raise ValueError('학습/검증 데이터가 겹칩니다: ' + key)
    return rows, manifest


def main(args):
    rows, manifest = load_dataset_files(args.data)
    print(json.dumps({'counts': {k: len(v) for k, v in rows.items()}, 'check': 'passed'}))
    if args.check_only:
        return
    if not args.base_model or not args.output:
        raise SystemExit('실제 학습에는 --base-model과 --output이 필요합니다.')
    if args.max_length < 128 or args.epochs <= 0 or args.learning_rate <= 0:
        raise SystemExit('학습 길이, epoch, learning rate를 확인하세요.')
    output = Path(args.output)
    if output.exists():
        raise SystemExit('학습 결과 덮어쓰기를 막기 위해 새로운 출력 경로를 지정하세요.')
    # Heavy dependencies are intentionally optional and loaded after preflight.
    import torch
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoTokenizer, AutoModelForCausalLM, set_seed
    from trl import SFTConfig, SFTTrainer

    if not torch.cuda.is_available():
        raise SystemExit('이 학습 스크립트는 CUDA GPU용입니다. 현재 Mac에서는 데이터 준비만 실행하세요.')
    set_seed(args.seed)
    tokenizer = AutoTokenizer.from_pretrained(args.base_model, revision=args.revision, trust_remote_code=False)
    if not tokenizer.chat_template:
        raise SystemExit('채팅 템플릿이 있는 causal instruction 모델을 선택하세요.')
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    for split, examples in rows.items():
        for index, row in enumerate(examples):
            tokens = tokenizer.apply_chat_template(row['prompt'] + row['completion'], tokenize=True)
            if len(tokens) > args.max_length:
                raise SystemExit(f'{split} 행 {index}: {len(tokens)} tokens. 증명이 잘리지 않도록 max-length를 늘리거나 데이터를 정리하세요.')
    bf16 = torch.cuda.is_bf16_supported()
    model = AutoModelForCausalLM.from_pretrained(
        args.base_model, revision=args.revision, trust_remote_code=False,
        torch_dtype=torch.bfloat16 if bf16 else torch.float16,
    )
    model.config.use_cache = False
    output.mkdir(parents=True)
    runtime = {'base_model': args.base_model, 'requested_revision': args.revision,
               'resolved_revision': getattr(model.config, '_commit_hash', None),
               'dataset_manifest_sha256': hashlib.sha256((Path(args.data) / 'manifest.json').read_bytes()).hexdigest(),
               'versions': {name: importlib.metadata.version(name) for name in ('torch', 'transformers', 'trl', 'peft', 'datasets')},
               'config': vars(args), 'status': 'started'}
    (output / 'training_manifest.json').write_text(json.dumps(runtime, indent=2))
    config = SFTConfig(
        output_dir=str(output), num_train_epochs=args.epochs, learning_rate=args.learning_rate,
        per_device_train_batch_size=1, per_device_eval_batch_size=1,
        gradient_accumulation_steps=8, gradient_checkpointing=True,
        max_length=args.max_length, completion_only_loss=True,
        bf16=bf16, fp16=not bf16, eval_strategy='epoch', save_strategy='epoch',
        save_total_limit=2, logging_steps=10, report_to='none', seed=args.seed, data_seed=args.seed,
    )
    trainer = SFTTrainer(
        model=model, args=config, processing_class=tokenizer,
        peft_config=LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, target_modules='all-linear', task_type='CAUSAL_LM'),
        train_dataset=Dataset.from_list([{k: r[k] for k in ('prompt', 'completion')} for r in rows['train']]),
        eval_dataset=Dataset.from_list([{k: r[k] for k in ('prompt', 'completion')} for r in rows['validation']]),
    )
    try:
        trainer.train()
        metrics = trainer.evaluate()
        trainer.save_model(str(output / 'adapter'))
        tokenizer.save_pretrained(str(output / 'adapter'))
        runtime.update(status='completed', validation_metrics=metrics)
    except BaseException as exc:
        runtime.update(status='failed', error=type(exc).__name__)
        raise
    finally:
        (output / 'training_manifest.json').write_text(json.dumps(runtime, indent=2))
    print('LoRA 저장 완료. 검증 loss는 증명 성공률이 아닙니다. 실제 Lean 평가 후 채택하세요.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--data', required=True)
    parser.add_argument('--check-only', action='store_true')
    parser.add_argument('--base-model')
    parser.add_argument('--revision', default='main', help='재현 가능한 실행에는 모델 commit SHA를 사용하세요.')
    parser.add_argument('--output')
    parser.add_argument('--epochs', type=float, default=1)
    parser.add_argument('--learning-rate', type=float, default=1e-4)
    parser.add_argument('--max-length', type=int, default=4096)
    parser.add_argument('--seed', type=int, default=42)
    main(parser.parse_args())
