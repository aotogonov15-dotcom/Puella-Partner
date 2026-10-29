"""Select PUBLIC candidate names from a saved scope; never read runtime files.

This is planning, not pin filling/admission. Missing dependencies and colliding
DLLs remain blocking; selectors cannot certify native selection or completeness.
"""
from pathlib import PureWindowsPath as Path
import re

# Entry/source evidence is described in docs/real-tts-bounded-runtime.md.
PARENT = {'yaml','_yaml','typing_extensions.py','shiboken6','tomli'}
WORKER = set('torch torchaudio torchcodec functorch transformers tokenizers huggingface_hub '
    'safetensors accelerate peft dacvae audiotools argbind librosa lazy_loader numpy numpy.libs '
    'scipy scipy.libs sklearn numba llvmlite llvmlite.libs soundfile.py _soundfile.py _soundfile_data '
    'cffi _cffi_backend.cp310-win_amd64.pyd pycparser silentcipher yaml _yaml packaging filelock '
    'fsspec tqdm regex requests urllib3 idna certifi charset_normalizer typing_extensions.py '
    'typing_inspection sympy mpmath networkx einops julius decorator.py joblib threadpoolctl.py '
    'pooch platformdirs soxr audioread msgpack pyloudnorm pystoi six.py setuptools _distutils_hack '
    'importlib_resources PIL jinja2 markupsafe psutil colorama'.split())
ALIASES = {'pyyaml':'yaml','typing_extensions':'typing_extensions.py','soundfile':'soundfile.py',
    'descript_audiotools':'audiotools','scikit_learn':'sklearn','decorator':'decorator.py',
    'threadpoolctl':'threadpoolctl.py','six':'six.py','pillow':'PIL','cffi':'cffi'}
QT = {'QtCore','QtGui','QtWidgets','QtMultimedia','QtMultimediaWidgets','QtNetwork','QtSvg'}


def select_saved_scope(saved):
    if set(saved['profiles']) != {'parent','worker'}:raise ValueError('two profiles required')
    result={}
    for profile, rows in saved['profiles'].items():
        selected=[]
        for row in rows:
            path=Path(row['path']);parts=list(path.parts)
            if 'site-packages' not in parts:
                # Keep declared public CPython/bootstrap/upstream/FFmpeg/OS names.
                # These remain candidates and need a fresh scope/pin review.
                reason='fixed CPython/bootstrap/entry or native/OS candidate; fresh review required'
            else:
                tail=parts[parts.index('site-packages')+1:]
                if not tail:continue
                top=tail[0]
                allowed=PARENT if profile=='parent' else WORKER
                if top.endswith('.dist-info'):
                    distribution=re.split(r'-\d',top)[0].replace('-','_')
                    accepted=ALIASES.get(distribution,distribution) in allowed
                    if profile=='parent' and distribution in {'pyside6','pyside6_addons','pyside6_essentials','shiboken6'}:
                        accepted=True
                elif top=='PySide6' and profile=='parent':
                    leaf=path.name; stem=path.stem
                    accepted=(len(tail)==2 and (leaf in {'__init__.py','_config.py','_git_pyside_version.py'}
                        or stem in QT or stem.replace('Qt6','Qt',1) in QT
                        or leaf.lower().startswith(('vcruntime','msvcp','concrt','vcomp','vccorlib','vcamp')))
                        or len(tail)>2 and (tail[1]=='support' or tail[1:3] in
                            [['plugins','platforms'],['plugins','multimedia'],['plugins','imageformats']]))
                else:accepted=top in allowed
                if not accepted or '__pycache__' in tail or path.suffix.lower() in {'.pyc','.whl'}:continue
                reason=('parent Qt/Media and configuration' if profile=='parent' else
                        'LocalWorker/preload/tokenizer/codec/reference decode/watermark dependency candidate')
            selected.append(dict(path=str(path),reason=reason))
        basenames={}
        for row in selected:
            path=Path(row['path'])
            if path.suffix.lower()=='.dll':basenames.setdefault(path.name.lower(),[]).append(str(path))
        result[profile]=dict(files=selected,duplicate_dlls={k:v for k,v in basenames.items() if len(v)>1})
    return dict(contract='personal-local-bounded-runtime-v2',profiles=result,
        admission='BLOCKED_PENDING_FRESH_SCOPE_PIN_AND_DLL_SELECTION',
        module_map='must be filled and reviewed from selected origins, never ambient discovery',
        dependency_closure='UNKNOWN',windows_loader_context='UNKNOWN')
