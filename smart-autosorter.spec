# -*- mode: python ; coding: utf-8 -*-
# ruff: noqa

import importlib.util
import os
import platform
import re
import sys

# Removed customtkinter
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

# Core machine learning and NLP dependencies required for offline processing
is_lite = os.environ.get("LITE_BUILD") == "1"
is_cpu = os.environ.get("CPU_BUILD") == "1"
ml_packages = []
ml_metadata_packages = []
datas = []
binaries = []
hiddenimports = list(collect_submodules("textual.widgets"))

excludes = [
    'tkinter', 'tcl', 'tk', '_tkinter', 'sqlite3', '_sqlite3',
    'nicegui', 'fastapi', 'uvicorn', 'starlette', 'socketio', 'engineio',
    'vbuild', 'httpx', 'websockets', 'watchfiles',
    'numba', 'llvmlite',
]
if is_lite:
    excludes.extend([
        'torch', 'torchvision', 'triton', 'nvidia', 'easyocr', 'scipy',
        'sklearn', 'scikit-learn', 'pandas', 'cv2', 'numpy', 'skimage',
        'scikit-image', 'sympy', 'lxml', 'mypy', 'matplotlib'
    ])
elif is_cpu:
    excludes.extend(['nvidia', 'triton'])

stage_dir = (
    os.path.abspath(workpath)
    if 'workpath' in locals() and workpath
    else os.path.join(
        os.path.dirname(os.path.abspath(SPEC)) if 'SPEC' in locals() else os.getcwd(),
        "build",
    )
)

if is_lite:
    os.makedirs(stage_dir, exist_ok=True)
    lite_marker_path = os.path.join(stage_dir, "LITE_BUILD")
    with open(lite_marker_path, "w", encoding="utf-8") as f:
        f.write("1\n")
    datas.append((os.path.abspath(lite_marker_path), "."))
    datas.append((os.path.abspath(lite_marker_path), "_internal"))
else:
    if is_cpu:
        os.makedirs(stage_dir, exist_ok=True)
        cpu_marker_path = os.path.join(stage_dir, "CPU_BUILD")
        with open(cpu_marker_path, "w", encoding="utf-8") as f:
            f.write("1\n")
        datas.append((os.path.abspath(cpu_marker_path), "."))
        datas.append((os.path.abspath(cpu_marker_path), "_internal"))
    ml_packages = [
        'torch', 'torchvision', 'easyocr', 'transformers', 'sklearn', 'llama_cpp',
        'onnxruntime', 'numpy', 'pandas', 'PIL', 'scipy'
    ]
    ml_metadata_packages = [
        'easyocr', 'transformers', 'onnxruntime', 'llama-cpp-python', 'torch'
    ]


def _normalize_pkg_name(name):
    """Canonicalize package/distribution names per PEP 503."""
    return re.sub(r"[-_.]+", "-", str(name).strip().lower()).strip("-")


def is_excluded_metadata(src_path, dest_path, excluded_pkgs):
    """Return True if a metadata tuple belongs to an excluded package."""
    excluded_norm = {_normalize_pkg_name(p) for p in excluded_pkgs}
    if "socketio" in excluded_norm:
        excluded_norm.add("python-socketio")
    if "engineio" in excluded_norm:
        excluded_norm.add("python-engineio")

    candidates = (
        str(dest_path).replace('\\', '/').split('/')
        + str(src_path).replace('\\', '/').split('/')
    )
    for part in candidates:
        part_lower = part.lower()
        stem = None
        if part_lower.endswith('.dist-info'):
            stem = part[:-10]
        elif part_lower.endswith('.egg-info'):
            stem = part[:-9]
        elif part_lower.endswith('.egg'):
            stem = part[:-4]
        if stem:
            dist_raw = re.split(r"-(?=\d)", stem, maxsplit=1)[0]
            dist_norm = _normalize_pkg_name(dist_raw)
            if dist_norm in excluded_norm:
                return True
            if "nvidia" in excluded_norm and dist_norm.startswith("nvidia-"):
                return True
            if "cv2" in excluded_norm and dist_norm.startswith("opencv-"):
                return True
            return False
    return False


# Collect all dynamic libraries, weights, and hidden imports for ML packages
for pkg in ml_packages:
    try:
        pkg_datas, pkg_binaries, pkg_hiddenimports = collect_all(pkg)
        datas.extend(pkg_datas)
        binaries.extend(pkg_binaries)
        hiddenimports.extend(pkg_hiddenimports)
    except Exception as e:
        raise RuntimeError(
            f"Packaging build failure: Could not collect required package '{pkg}': {e}"
        ) from e

# Preserve runtime .dist-info metadata recursively for smart-autosorter and ML packages
seen_metadata_dests = {
    str(item[1]).replace('\\', '/')
    for item in datas
    if isinstance(item, (tuple, list)) and len(item) >= 2
}
excluded_canonical = {_normalize_pkg_name(p) for p in excludes}
for meta_pkg in ['smart-autosorter', *ml_metadata_packages]:
    if _normalize_pkg_name(meta_pkg) in excluded_canonical:
        continue
    try:
        meta_entries = copy_metadata(meta_pkg, recursive=True)
    except Exception as e:
        raise RuntimeError(
            f"Packaging build failure: Could not collect metadata for required package '{meta_pkg}': {e}"
        ) from e
    for entry in meta_entries:
        if not (isinstance(entry, (tuple, list)) and len(entry) >= 2):
            continue
        m_src, m_dest = entry[0], entry[1]
        if is_excluded_metadata(m_src, m_dest, excludes):
            continue
        norm_m_dest = str(m_dest).replace('\\', '/')
        if norm_m_dest not in seen_metadata_dests:
            seen_metadata_dests.add(norm_m_dest)
            datas.append(entry)

# Bundle required jsonschema data assets (fail closed if missing)
required_schema_packages = ('jsonschema', 'jsonschema_specifications', 'referencing')
for schema_pkg in required_schema_packages:
    try:
        s_datas = collect_data_files(schema_pkg)
        if s_datas:
            datas.extend(s_datas)
    except Exception as e:
        raise RuntimeError(
            f"Packaging build failure: Could not collect data files for required schema package '{schema_pkg}': {e}"
        ) from e

# Explicitly guard optional legacy rfc3987 aliases so absent aliases do not mask required failures
optional_schema_packages = ('rfc3987_syntax', 'rfc3987')
for optional_schema_pkg in optional_schema_packages:
    if importlib.util.find_spec(optional_schema_pkg) is None:
        continue
    try:
        s_datas = collect_data_files(optional_schema_pkg)
        if s_datas:
            datas.extend(s_datas)
    except Exception as e:
        raise RuntimeError(
            f"Packaging build failure: Could not collect data files for installed optional schema package '{optional_schema_pkg}': {e}"
        ) from e

# Bundle secure database shared libraries directly from the active virtual environment
sqlcipher_spec = importlib.util.find_spec("sqlcipher3")
if sqlcipher_spec and sqlcipher_spec.submodule_search_locations:
    sqlcipher_dir = sqlcipher_spec.submodule_search_locations[0]
    for root, dirs, files in os.walk(sqlcipher_dir):
        for file in files:
            abs_file_path = os.path.join(root, file)
            rel_path = os.path.relpath(abs_file_path, sqlcipher_dir)
            rel_dir = os.path.dirname(rel_path).replace('\\', '/')
            if rel_dir in ('.', ''):
                dest_dir = 'sqlcipher3'
            else:
                dest_dir = f'sqlcipher3/{rel_dir}'
            
            # Identify platform-specific binary extensions (.dll, .dylib, .so, .pyd)
            file_lower = file.lower()
            if file_lower.endswith(('.dll', '.dylib', '.so', '.pyd')) or '.so.' in file_lower:
                binaries.append((abs_file_path, dest_dir))
            else:
                datas.append((abs_file_path, dest_dir))
else:
    raise RuntimeError(
        "Packaging build failure: sqlcipher3 not found in active environment."
    )

# Note: offline_bundle model weights are excluded from embedded datas and packaged into sidecar smart-autosorter-models.zip

# Explicitly bundle documentation files and compiled diagrams
docs_dir = 'docs'
if os.path.exists(docs_dir):
    for root, _dirs, files in os.walk(docs_dir):
        for file in sorted(files):
            if file.endswith('.md'):
                abs_path = os.path.abspath(os.path.join(root, file))
                rel_dir = os.path.relpath(root, docs_dir).replace('\\', '/')
                dest_dir = 'docs' if rel_dir in ('.', '') else f'docs/{rel_dir}'
                datas.append((abs_path, dest_dir))

diagrams_dir = os.path.join('docs', 'assets', 'diagrams')
if os.path.exists(diagrams_dir):
    for root, _dirs, files in os.walk(diagrams_dir):
        for file in sorted(files):
            if file.endswith('.svg'):
                abs_path = os.path.abspath(os.path.join(root, file))
                datas.append((abs_path, 'docs/assets/diagrams'))

# On Windows, find and bundle any dependent OpenSSL/SQLCipher DLLs from the active Python or virtualenv environments
if (platform.system().lower() == "windows" or sys.platform == "win32") and "pytest" not in sys.modules:
    search_dirs = []
    # Prioritize active virtual environment (sys.prefix) and its subdirectories
    if sys.prefix:
        search_dirs.append(sys.prefix)
        for sub in ["Library/bin", "DLLs", "Scripts"]:
            p = os.path.join(sys.prefix, sub.replace("/", os.sep))
            if os.path.isdir(p):
                search_dirs.append(p)
                
    # Fallback to base python prefix (sys.base_prefix) and its subdirectories only if different
    if sys.base_prefix and sys.base_prefix != sys.prefix:
        search_dirs.append(sys.base_prefix)
        for sub in ["Library/bin", "DLLs", "Scripts"]:
            p = os.path.join(sys.base_prefix, sub.replace("/", os.sep))
            if os.path.isdir(p):
                search_dirs.append(p)
                
    # Finally, check executable directory
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir and exe_dir not in search_dirs:
        search_dirs.append(exe_dir)
                
    # Also add directories from system PATH to find system-installed OpenSSL DLLs on GHA Windows runner
    path_dirs = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = d.strip().strip('"')
        if cleaned:
            try:
                cleaned_lower = cleaned.lower()
                is_candidate_dir = (
                    "openssl" in cleaned_lower
                    or "ssl" in cleaned_lower
                    or "sqlcipher" in cleaned_lower
                    or "sqlite" in cleaned_lower
                    or "git" in cleaned_lower
                    or "python" in cleaned_lower
                    or "venv" in cleaned_lower
                    or "site-packages" in cleaned_lower
                )
                p_abs = os.path.abspath(cleaned).lower().replace('\\', '/')
                is_sys_dir = (
                    "system32" in p_abs
                    or "syswow64" in p_abs
                    or p_abs == "c:/windows"
                    or p_abs.startswith("c:/windows/")
                )
                if is_candidate_dir and not is_sys_dir and os.path.isdir(cleaned):
                    path_dirs.append(cleaned)
            except Exception:
                pass
    for path_dir in path_dirs:
        if path_dir not in search_dirs:
            search_dirs.append(path_dir)
            
    # Also add common/standard Windows OpenSSL, MSVC Redist, and UCRT installation directories
    common_redist_dirs = [
        "C:\\Program Files\\OpenSSL-Win64\\bin",
        "C:\\Program Files\\OpenSSL\\bin",
        "C:\\Program Files\\OpenSSL-Win64",
        "C:\\Program Files\\OpenSSL",
        "C:\\OpenSSL-Win64\\bin",
        "C:\\OpenSSL-Win64",
        "C:\\Program Files\\Common Files\\SSL",
        "C:\\Program Files\\Microsoft Visual Studio\\2022\\Enterprise\\VC\\Redist\\MSVC",
        "C:\\Program Files\\Microsoft Visual Studio\\2022\\Community\\VC\\Redist\\MSVC",
        "C:\\Program Files\\Microsoft Visual Studio\\2022\\BuildTools\\VC\\Redist\\MSVC",
        "C:\\Program Files (x86)\\Microsoft Visual Studio\\2019\\Enterprise\\VC\\Redist\\MSVC",
        "C:\\Program Files (x86)\\Microsoft Visual Studio\\2019\\Community\\VC\\Redist\\MSVC",
        "C:\\Program Files (x86)\\Microsoft Visual Studio\\2019\\BuildTools\\VC\\Redist\\MSVC",
        "C:\\Program Files (x86)\\Windows Kits\\10\\Redist",
        "C:\\Program Files\\Windows Kits\\10\\Redist",
        "C:\\Windows\\System32",
        "C:\\Windows\\SysWOW64",
    ]
    vc_redist_env = os.environ.get("VCToolsRedistDir")
    if vc_redist_env and os.path.isdir(vc_redist_env):
        common_redist_dirs.append(vc_redist_env)

    for cod in common_redist_dirs:
        if os.path.isdir(cod):
            if cod not in search_dirs:
                search_dirs.append(cod)
            # Recursively append candidate CRT subdirectories (e.g. x64, ucrt/DLLs)
            for root, dirs, files in os.walk(cod):
                if any(f.lower().endswith(".dll") for f in files):
                    if root not in search_dirs:
                        search_dirs.append(root)

    found_dll_names = set()
    found_dlls = set()
    dll_patterns = [
        "libcrypto", "libssl", "sqlcipher", "libsqlcipher", "sqlite3",
        "msvcp140", "vcruntime140", "vcruntime140_1", "concrt140", "vcomp140",
        "ucrtbase", "api-ms-win-crt-"
    ]
    
    # 1. Check recursively inside the installed sqlcipher3 package directory itself for any DLLs
    if sqlcipher_spec and sqlcipher_spec.submodule_search_locations:
        sqlcipher_dir = sqlcipher_spec.submodule_search_locations[0]
        for root, dirs, files in os.walk(sqlcipher_dir):
            for file in files:
                file_lower = file.lower()
                if file_lower.endswith(".dll"):
                    dll_path = os.path.abspath(os.path.join(root, file))
                    if file_lower not in found_dll_names:
                        found_dll_names.add(file_lower)
                        found_dlls.add(dll_path)
                        print(f"Bundling required Windows dependency DLL from sqlcipher3 package: {dll_path}")
                        binaries.append((dll_path, '.'))
                        binaries.append((dll_path, 'sqlcipher3'))

    # 2. Check the standard search directories for matching DLL patterns
    for s_dir in search_dirs:
        if not s_dir or not os.path.isdir(s_dir):
            continue
        try:
            files_in_dir = os.listdir(s_dir)
        except Exception as scan_err:
            print(f"Warning: Could not list directory {s_dir} during DLL discovery: {scan_err}")
            continue
        for file in files_in_dir:
            file_lower = file.lower()
            if file_lower.endswith(".dll") and any(pat in file_lower for pat in dll_patterns):
                dll_path = os.path.abspath(os.path.join(s_dir, file))
                if file_lower not in found_dll_names:
                    found_dll_names.add(file_lower)
                    found_dlls.add(dll_path)
                    print(f"Bundling required Windows dependency DLL: {dll_path}")
                    # Place in root and sqlcipher3 to be absolutely certain it's resolved
                    binaries.append((dll_path, '.'))
                    binaries.append((dll_path, 'sqlcipher3'))

# Path normalization and inline path assertion helpers for executable packaging
def normalize_dest_path(path_str):
    """Normalize target destination paths inside the virtual environment to use forward slashes."""
    if not path_str:
        return path_str
    norm = str(path_str).replace('\\', '/')
    while '//' in norm:
        norm = norm.replace('//', '/')
    if len(norm) > 1 and norm.endswith('/'):
        norm = norm.rstrip('/')
    return norm


def normalize_collection(items):
    """Normalize destination paths in datas and binaries prior to Analysis."""
    normalized = []
    for item in items:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            src = item[0]
            dest = normalize_dest_path(item[1])
            rest = list(item[2:])
            normalized.append((src, dest, *rest))
        else:
            normalized.append(item)
    return normalized


def normalize_toc(toc_list):
    """Normalize destination paths in Analysis outputs (a.binaries, a.datas)."""
    new_toc = []
    for item in toc_list:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            dest_name = normalize_dest_path(item[0])
            src_path = item[1]  # Host filesystem path left untouched
            rest = list(item[2:])
            new_toc.append((dest_name, src_path, *rest))
        else:
            new_toc.append(item)
    return new_toc


def assert_no_backslashes_in_dest_paths(collection, name, is_pre_analysis=False):
    """Inline path assertion: verify that no destination path contains active backslashes."""
    invalid = []
    for item in collection:
        if isinstance(item, (tuple, list)) and len(item) >= (2 if is_pre_analysis else 1):
            dest = item[1] if is_pre_analysis else item[0]
            if isinstance(dest, str) and '\\' in dest:
                invalid.append(dest)
    if invalid:
        raise ValueError(
            f"Packaging build failure: Active backslashes detected in destination paths for '{name}':\n"
            + "\n".join(f"  - {p}" for p in invalid[:10])
        )


datas = normalize_collection(datas)
binaries = normalize_collection(binaries)

assert_no_backslashes_in_dest_paths(datas, "datas", is_pre_analysis=True)
assert_no_backslashes_in_dest_paths(binaries, "binaries", is_pre_analysis=True)

a = Analysis(
    ['app/main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['scripts/pyinstaller_rthook_sqlite3.py'],
    excludes=excludes,
    noarchive=False,
)

# Filter out Tcl/Tk components unconditionally to reduce bundle size on all platforms
def is_tcl_tk_asset(name):
    name_lower = name.lower().replace('\\', '/')
    parts = name_lower.split('/')
    for p in parts:
        if p in ('_tcl_data', '_tk_data', 'tcl', 'tk', 'tcl8', 'tk8', 'tcl9', 'tk9'):
            return True
        if p.startswith('libtcl') or p.startswith('libtk'):
            return True
        if p.startswith('tcl8') or p.startswith('tk8') or p.startswith('tcl9') or p.startswith('tk9'):
            return True
        if '_tkinter' in p:
            return True
        if p in ('tcl.framework', 'tk.framework'):
            return True
    return False

# Exclude non-essential heavy development or test folders, keeping core weights/models/binaries
def is_prunable_asset(name):
    name_lower = name.lower().replace('\\', '/')
    parts = name_lower.split('/')

    # Protect runtime distribution metadata (.dist-info / .egg-info) so Syft reads intact metadata
    if any(p.endswith(('.dist-info', '.egg-info')) or p == 'egg-info' for p in parts):
        return False
    
    # Protect bundled documentation markdown files and SVG diagrams
    norm_path = name_lower.removeprefix('./').lstrip('/')
    if norm_path.startswith('docs/') and norm_path.endswith(('.md', '.svg')):
        return False

    # Safety Rule: Core weights, model files, and crucial bin targets must NEVER be pruned.
    safety_keywords = ("weight", "bin", "model", "checkpoint", "offline_bundle", "easyocr", "scipy")
    if any(sk in name_lower for sk in safety_keywords):
        return False
        
    # Non-essential development/test folder names
    prune_folders = {
        'tests', 'test', 'include', 'cmake', 'headers', 'examples', 
        'benchmarks', 'docs', 'documentation', 'test_data', 'testing'
    }
    
    # If any parent directory matches a prune folder
    if any(p in prune_folders for p in parts):
        return True
        
    # Exclude files with non-essential extensions (development header files, markdown docs, text files)
    # as long as they don't contain safety keywords
    if name_lower.endswith(('.h', '.hpp', '.c', '.cpp', '.cmake', '.rst', '.md')):
        return True
        
    return False


# Prevent any standard non-cryptographic sqlite binaries from being bundled
def is_standard_sqlite_binary(dest_name, src_path):
    dest_lower = dest_name.lower().replace('\\', '/')
    src_lower = src_path.lower().replace('\\', '/')
    
    # Identify any standard sqlite3 binary files
    if any(term in dest_lower for term in ('sqlite3', '_sqlite3')):
        # Allow it only if it originates from the sqlcipher3 package
        if 'sqlcipher3' in src_lower:
            return False
            
        # Build list of virtualenv directories to check
        venv_dirs = []
        v_env = os.environ.get("VIRTUAL_ENV")
        if v_env:
            venv_dirs.append(os.path.abspath(v_env))
        if "pytest" not in sys.modules:
            local_venv = os.path.abspath(os.path.join(os.path.dirname(__file__) if '__file__' in locals() else '.', ".venv"))
            if os.path.exists(local_venv) and local_venv not in venv_dirs:
                venv_dirs.append(local_venv)
        if sys.prefix and os.path.abspath(sys.prefix) not in venv_dirs:
            venv_dirs.append(os.path.abspath(sys.prefix))
            
        for vd in venv_dirs:
            prefix_lower = vd.lower().replace('\\', '/')
            if prefix_lower in src_lower:
                return False
                
        if sys.base_prefix:
            base_lower = sys.base_prefix.lower().replace('\\', '/')
            if base_lower in src_lower:
                return True
                
        return True
    return False


# Find and preserve the custom sqlite3.dll path if available to redirect standard dependencies
custom_sqlite3_dll = None
if "pytest" not in sys.modules:
    if sqlcipher_spec and sqlcipher_spec.submodule_search_locations:
        sqlcipher_dir = sqlcipher_spec.submodule_search_locations[0]
        for root, dirs, files in os.walk(sqlcipher_dir):
            for file in files:
                if file.lower() == "sqlite3.dll":
                    custom_sqlite3_dll = os.path.abspath(os.path.join(root, file))
                    break
            if custom_sqlite3_dll:
                break

    if not custom_sqlite3_dll:
        # Build list of virtualenv directories to search
        venv_dirs = []
        v_env = os.environ.get("VIRTUAL_ENV")
        if v_env:
            venv_dirs.append(os.path.abspath(v_env))
        local_venv = os.path.abspath(os.path.join(os.path.dirname(__file__) if '__file__' in locals() else '.', ".venv"))
        if os.path.exists(local_venv) and local_venv not in venv_dirs:
            venv_dirs.append(local_venv)
        if sys.prefix and os.path.abspath(sys.prefix) not in venv_dirs:
            venv_dirs.append(os.path.abspath(sys.prefix))
            
        for vd in venv_dirs:
            prefix_lower = vd.lower().replace('\\', '/')
            base_lower = sys.base_prefix.lower().replace('\\', '/') if sys.base_prefix else None
            
            # Check standard candidate paths inside virtualenv first
            for sub in [
                "Library/bin", "DLLs", "Scripts",
                "Lib/site-packages/sqlcipher3", "Lib/site-packages/sqlcipher3/.libs", "Lib/site-packages/sqlcipher3.libs",
                "Lib/site-packages/pysqlcipher3", "Lib/site-packages/pysqlcipher3.libs", "Lib/site-packages/pysqlcipher3/dlls", "Lib/site-packages/pysqlcipher3/bin"
            ]:
                candidate_dir = os.path.join(vd, sub.replace("/", os.sep))
                if os.path.isdir(candidate_dir):
                    try:
                        for f in os.listdir(candidate_dir):
                            if f.lower() in ("sqlite3.dll", "sqlcipher.dll", "libsqlcipher.dll"):
                                candidate_path = os.path.abspath(os.path.join(candidate_dir, f))
                                cand_lower = candidate_path.lower().replace('\\', '/')
                                if not (base_lower and base_lower in cand_lower and base_lower != prefix_lower):
                                    custom_sqlite3_dll = candidate_path
                                    break
                    except Exception:
                        pass
                if custom_sqlite3_dll:
                    break
            if custom_sqlite3_dll:
                break


# Exclude Quasar framework files, Vue assets, HTML templates, and static web assets
def is_web_asset(name):
    name_lower = name.lower().replace('\\', '/')
    norm_path = name_lower.removeprefix('./').lstrip('/')
    # scikit-learn reads sklearn/utils/_repr_html/*.css at import time
    if norm_path.startswith('sklearn/utils/_repr_html/') and norm_path.endswith('.css'):
        return False
    parts = norm_path.split('/')
    for p in parts:
        if p in ('quasar', 'vue', 'nicegui', 'static_assets', 'templates', 'vbuild'):
            return True
        if 'quasar' in p or 'vue' in p or 'nicegui' in p:
            return True
    if name_lower.endswith(('.html', '.htm', '.css', '.js.map', '.ico')):
        return True
    return False


new_binaries = []
for x in a.binaries:
    dest_name, src_path = x[0], x[1]
    dest_lower = dest_name.lower().replace('\\', '/')
    src_lower = src_path.lower().replace('\\', '/')
    
    if is_tcl_tk_asset(dest_name) or is_prunable_asset(dest_name) or is_web_asset(dest_name):
        continue
        
    # Redirect standard sqlite3.dll to our custom one instead of discarding it to satisfy pefile/dependency requirements
    if dest_lower.endswith("sqlite3.dll") and custom_sqlite3_dll:
        if 'sqlcipher3' not in src_lower:
            print(f"Redirecting standard sqlite3.dll dependency {src_path} -> custom {custom_sqlite3_dll}")
            new_binaries.append((dest_name, custom_sqlite3_dll, x[2]))
            continue

    if is_standard_sqlite_binary(dest_name, src_path):
        print(f"Filtering out standard sqlite binary: {dest_name} from {src_path}")
        continue
        
    new_binaries.append(x)

a.binaries = normalize_toc(new_binaries)
a.datas = normalize_toc([x for x in a.datas if not is_tcl_tk_asset(x[0]) and not is_prunable_asset(x[0]) and not is_web_asset(x[0])])

assert_no_backslashes_in_dest_paths(a.binaries, "a.binaries")
assert_no_backslashes_in_dest_paths(a.datas, "a.datas")

pyz = PYZ(a.pure)

exe_cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='smart-autosorter',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe_cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='smart-autosorter',
)
