# -*- mode: python ; coding: utf-8 -*-
import os
import sys
sys.setrecursionlimit(20000)
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs, collect_data_files

datas = [
    ('ui/index.html', 'ui'),
    ('assets', 'assets'),
    ('engine/locker_core.dll', 'engine'),
    ('FaceRecog-Engine/models/antispoof_minifasv2.onnx', 'FaceRecog-Engine/models'),
    ('FaceRecog-Engine/models/midas_v21_small_256.onnx', 'FaceRecog-Engine/models'),
    ('FaceRecog-Engine/models/models/buffalo_l/det_10g.onnx', 'FaceRecog-Engine/models/models/buffalo_l'),
    ('FaceRecog-Engine/models/models/buffalo_l/w600k_r50.onnx', 'FaceRecog-Engine/models/models/buffalo_l'),
]
binaries = []
hiddenimports = [
    'webview', 'argon2', 'cryptography', 'cryptography.hazmat.primitives.ciphers.aead',
    'cryptography.hazmat.primitives.kdf.hkdf', 'cryptography.hazmat.primitives.hashes',
    'win32crypt', 'win32gui', 'win32ts', 'win32con', 'win32api',
    'customtkinter', 'pygame', 'onnxruntime', 'cv2', 'anti_re', 'native_core', 'crypto_envelope',
    'ai_regex', 'access_log', 'config', 'face_auth', 'local_anchor', 'pin_auth',
    'recovery_auth', 'session_watch', 'state_binding', 'vault_mount', 'vault_secret',
    '_elevated_helper', 'ui.app', 'ui.decoy_app', 'ui.appdata', 'ui.games',
    'facerecog_engine', 'facerecog_engine.enrollment', 'facerecog_engine.template_store',
]

binaries.extend(collect_dynamic_libs('onnxruntime'))
datas.extend(collect_data_files('onnxruntime', includes=['capi/*']))
hiddenimports.extend([
    'onnxruntime.capi',
    'onnxruntime.capi._pybind_state',
    'onnxruntime.capi.onnxruntime_inference_collection',
    'onnxruntime.capi.onnxruntime_pybind11_state',
    'onnxruntime.capi.onnxruntime_validation',
    'clr', 'clr_loader', 'pythonnet', 'cffi', '_cffi_backend',
])

for pkg in ('customtkinter', 'webview', 'clr_loader', 'pythonnet'):
    d, b, h = collect_all(pkg)
    datas.extend(d)
    binaries.extend(b)
    hiddenimports.extend(h)

a = Analysis(
    ['main.py'],
    pathex=['.', 'engine', 'ui', 'FaceRecog-Engine'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'simsimd', 'albumentations', 'scipy', 'pandas', 'pyarrow',
        'numba', 'llvmlite', 'torch', 'torchvision', 'torchaudio', 'matplotlib',
        'IPython', 'notebook', 'PyQt5', 'PyQt6', 'PySide2', 'PySide6',
        'sklearn', 'scikit-learn', 'transformers', 'datasets', 'tokenizers',
        'boto3', 'botocore', 's3transfer', 'pydub', 'pytest', 'pygments',
        'rich', 'pydantic', 'jsonschema', 'fsspec', 'anyio', 'opentelemetry',
        'librosa', 'soundfile', 'yt_dlp', 'sympy', 'onnx',
        'onnxruntime.quantization', 'onnxruntime.training', 'onnxruntime.transformers',
        'onnxruntime.tools', 'onnxruntime.backend', 'tensorflow', 'keras', 'jax',
    ],
    noarchive=False,
    optimize=2,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='ks_core',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/kushal_studios_icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=['*.onnx', 'locker_core.dll', 'onnxruntime*.dll', 'ClrLoader.dll', 'Python.Runtime.dll', 'WebView2Loader.dll', 'Microsoft.Web.WebView2*.dll'],
    name='ks_core',
)
