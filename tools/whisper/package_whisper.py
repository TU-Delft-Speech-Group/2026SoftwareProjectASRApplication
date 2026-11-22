import json
import hashlib
import zipfile
import os
import shutil
import sys

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()

def package(model_dir, output_name, model_name, language='en'):
    """Package Whisper ONNX files into an .asrmodel."""
    
    # Map source filenames to package filenames
    file_map = {
        'encoder_model.onnx': 'encoder.onnx',
        'decoder_model.onnx': 'decoder.onnx',
        'tokenizer.json': 'tokenizer.json',
    }
    
    # Verify all files exist
    for src in file_map:
        path = os.path.join(model_dir, src)
        if not os.path.exists(path):
            print(f"ERROR: Missing {path}")
            sys.exit(1)
    
    # Build manifest
    files_block = {}
    for src, dest in file_map.items():
        path = os.path.join(model_dir, src)
        files_block[dest] = {
            'sha256': sha256_file(path),
            'size': os.path.getsize(path),
        }
    
    manifest = {
        'format_version': '3',
        'engine': 'whisper',
        'model_name': model_name,
        'vocab': {
            'language': language,
            'task': 'transcribe',
        },
        'files': files_block,
    }
    
    print(f"Manifest:\n{json.dumps(manifest, indent=2)}\n")
    
    # Create .asrmodel (ZIP)
    output_path = f"{output_name}.asrmodel"
    with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        # Write manifest
        zf.writestr('manifest.json', json.dumps(manifest, indent=2))
        
        # Write model files
        for src, dest in file_map.items():
            src_path = os.path.join(model_dir, src)
            print(f"  Adding {src} -> {dest} ({os.path.getsize(src_path)/1e6:.1f} MB)")
            zf.write(src_path, dest)
    
    size = os.path.getsize(output_path)
    print(f"\nCreated: {output_path} ({size/1e6:.1f} MB)")
    return output_path

def package_kv(encoder, cross_kv, decoder_step, tokenizer, output_name, model_name, language='en'):
    """Package a KV-cache Whisper model: decoder.onnx is the one-token decoder_step,
    cross_kv.onnx sits next to it (the app switches to the KV pipeline when it exists)."""
    files = {
        'encoder.onnx': encoder,
        'decoder.onnx': decoder_step,
        'cross_kv.onnx': cross_kv,
        'tokenizer.json': tokenizer,
    }
    for dest, src in files.items():
        if not os.path.exists(src):
            sys.exit(f"ERROR: Missing {src} (for {dest})")
    manifest = {
        'format_version': '3',
        'engine': 'whisper',
        'model_name': model_name,
        'vocab': {'language': language, 'task': 'transcribe'},
        'decoder': 'kv_step',
        'files': {d: {'sha256': sha256_file(s), 'size': os.path.getsize(s)} for d, s in files.items()},
    }
    print(f"Manifest:\n{json.dumps(manifest, indent=2)}\n")
    output_path = f"{output_name}.asrmodel"
    with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('manifest.json', json.dumps(manifest, indent=2))
        for dest, src in files.items():
            print(f"  Adding {src} -> {dest} ({os.path.getsize(src)/1e6:.1f} MB)")
            zf.write(src, dest)
    print(f"\nCreated: {output_path} ({os.path.getsize(output_path)/1e6:.1f} MB)")
    return output_path


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Package Whisper ONNX files into an .asrmodel for the app.")
    sub = ap.add_subparsers(dest="kind", required=True)
    f = sub.add_parser("full", help="encoder + full decoder (decoder re-runs all tokens)")
    f.add_argument("--dir", required=True, help="folder with encoder_model.onnx, decoder_model.onnx, tokenizer.json")
    k = sub.add_parser("kv", help="KV-cache model: encoder + cross_kv + decoder_step")
    k.add_argument("--encoder", required=True)
    k.add_argument("--cross-kv", required=True)
    k.add_argument("--decoder-step", required=True)
    k.add_argument("--tokenizer", required=True)
    for p in (f, k):
        p.add_argument("--name", required=True, help="model name shown in the app, also the file name")
        p.add_argument("--lang", default="en")
        p.add_argument("--out-dir", default=".")
    a = ap.parse_args()
    os.makedirs(a.out_dir, exist_ok=True)
    out = os.path.join(a.out_dir, a.name)
    if a.kind == "full":
        package(a.dir, out, a.name, a.lang)
    else:
        package_kv(a.encoder, a.cross_kv, a.decoder_step, a.tokenizer, out, a.name, a.lang)


if __name__ == '__main__':
    main()
