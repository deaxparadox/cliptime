import hashlib
import json
import tempfile
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from cliptime.model_spec import MODEL_KEY, REPOSITORY, REVISION

MODEL_FILENAME = 'model_quint8_avx2.onnx'
MAX_CONTENT_TOKENS = 254
ARTIFACTS = {
    'tokenizer.json': 'be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037',
    f'onnx/{MODEL_FILENAME}': 'b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21',
    'README.md': 'dcd602d2fd35c203a247304a06fec6654a12f7941b739f9221a064fe8dc3b7f0',
}


def model_dir(cache: Path) -> Path:
    return cache / f'all-MiniLM-L6-v2-{REVISION}-avx2'


def install_model(cache: Path) -> Path:
    directory = model_dir(cache)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    base_url = f'https://huggingface.co/{REPOSITORY}/resolve/{REVISION}'
    for source, expected_digest in ARTIFACTS.items():
        destination = directory / Path(source).name
        if destination.is_file():
            with destination.open('rb') as current:
                if hashlib.file_digest(current, 'sha256').hexdigest() == expected_digest:
                    continue
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            staged = Path(temporary) / destination.name
            digest = hashlib.sha256()
            with urlopen(f'{base_url}/{source}', timeout=60) as response, staged.open('wb') as output:
                while chunk := response.read(1024 * 1024):
                    digest.update(chunk)
                    output.write(chunk)
            if digest.hexdigest() != expected_digest:
                raise ValueError(f'Model artifact checksum failed for {source}')
            staged.replace(destination)
    manifest = {'repository': REPOSITORY, 'revision': REVISION, 'license': 'Apache-2.0', 'sha256': ARTIFACTS}
    (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return directory


class MiniLM:
    model_key = MODEL_KEY

    def __init__(self, cache: Path):
        directory = model_dir(cache)
        tokenizer_file = directory / 'tokenizer.json'
        model_file = directory / MODEL_FILENAME
        if not tokenizer_file.is_file() or not model_file.is_file():
            raise FileNotFoundError('Model files are missing. Run `cliptime model-install` first.')
        self.tokenizer = Tokenizer.from_file(str(tokenizer_file))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        self.cls_id = self.tokenizer.token_to_id('[CLS]')
        self.sep_id = self.tokenizer.token_to_id('[SEP]')
        self.pad_id = self.tokenizer.token_to_id('[PAD]')
        if None in (self.cls_id, self.sep_id, self.pad_id):
            raise ValueError('Model tokenizer is missing required special tokens')
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model_file), options, providers=['CPUExecutionProvider'])
        self.input_names = {item.name for item in self.session.get_inputs()}

    def encode(self, text: str, *, include_tail: bool = False) -> np.ndarray:
        tokens = self.tokenizer.encode(text, add_special_tokens=False).ids
        chunks = [tokens[:MAX_CONTENT_TOKENS]]
        if include_tail and len(tokens) > MAX_CONTENT_TOKENS:
            chunks.append(tokens[-MAX_CONTENT_TOKENS:])
        token_rows = [[self.cls_id, *chunk, self.sep_id] for chunk in chunks]
        width = max(map(len, token_rows))
        ids = np.full((len(token_rows), width), self.pad_id, dtype=np.int64)
        mask = np.zeros_like(ids)
        for index, row in enumerate(token_rows):
            ids[index, :len(row)] = row
            mask[index, :len(row)] = 1
        inputs = {'input_ids': ids, 'attention_mask': mask, 'token_type_ids': np.zeros_like(ids)}
        hidden = self.session.run(['last_hidden_state'], {name: inputs[name] for name in self.input_names})[0]
        pooled = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        normalized = pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)
        return normalized.astype('<f4')
